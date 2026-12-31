"""Installed cold-start V2 quarantine observation, never execution authority.

The OS service owner provisions a separate private canonical trust root and
independently retains the enrollment, trusted catalog digest and exact registry
revision/full financial commitment there. Never derive those pins from the stores being inspected. A clean
observation does not authenticate market marks, resolve an interrupted
operation, or authorize an order. No mutation, deadline reset or recovery
retry is exposed. A clean marker now requires exact predecessor content in read-only snapshots.
Coordinated rollback of the independent trust root and hostile OS owners
remain outside this observation contract.
"""
from contextlib import closing
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

from ._enrolled_synthetic_fixture import _file_pin, _DIGEST
from ._financial_operation_registry import _read, _require_enrollment, _revision, _digest
from ._financial_preflight import _catalog, _financial_state_commitment_locked
from ._receipt_persistence_v2 import _v2_history_locked
from ._independent_veto_prepare import _identity, _read_locked
from ._owner_loss_settlement_recovery import _read_owner_file

_FIXED_ROOT = Path("/var/lib/alphora/v2-quarantine-v1")
_ERROR = "INSTALLED_V2_QUARANTINE_UNVERIFIED"


def _configured_root():
    uid = os.geteuid()
    for path in (*reversed(_FIXED_ROOT.parents), _FIXED_ROOT):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, uid)
                or info.st_mode & 0o022):
            raise ValueError(_ERROR)
        if path == _FIXED_ROOT and (info.st_uid != uid or info.st_mode & 0o077):
            raise ValueError(_ERROR)
    return _FIXED_ROOT


def _report(status):
    return {"scope": "offline-v2-cold-quarantine-v1", "status": status,
            "new_admission_allowed": False, "retry_allowed": False,
            "rollover_allowed": False}


def _observe(path, reader):
    # Do not create missing stores or take a financial writer lock.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro",
                                 uri=True, timeout=1, isolation_level=None)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA trusted_schema").fetchone() != (0,):
            raise ValueError(_ERROR)
        if db.execute("PRAGMA journal_mode").fetchone()[0] not in ("delete", "wal"):
            raise ValueError(_ERROR)
        db.execute("BEGIN")
        return reader(db)


def _read_status(root):
    # Private implementation: the installed entry point selects the fixed
    # root. No caller/request/environment-selected root in that entry point.
    if root.resolve(strict=True) != root:
        raise ValueError(_ERROR)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError(_ERROR)
        raw = _read_owner_file(fd, "quarantine.json", 8192)
        pin = _read_owner_file(fd, "quarantine.sha256", 65)
        if (len(pin) != 65 or pin[-1:] != b"\n"
                or not _DIGEST.fullmatch(pin[:-1].decode("ascii"))
                or not compare_digest(sha256(raw).hexdigest().encode("ascii"), pin[:-1])):
            raise ValueError(_ERROR)
        doc = json.loads(raw.decode("ascii"))
        if (type(doc) is not dict or raw != json.dumps(
                doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                allow_nan=False).encode("ascii")
                or set(doc) != {"domain", "identity", "registry", "authority",
                                "financial", "revision", "commitment", "catalog"}
                or doc["domain"] != "offline-v2-cold-quarantine-v2"
                or type(doc["identity"]) is not list or len(doc["identity"]) != 3):
            raise ValueError(_ERROR)
        identity = tuple(map(_identity, doc["identity"]))
        if identity[0] == identity[1]:
            raise ValueError(_ERROR)
        revision = _revision(doc["revision"])
        commitment = _digest(doc["commitment"])
        catalog_pin = _digest(doc["catalog"])

        def paths():
            result = tuple(_file_pin(doc[key]) for key in ("registry", "authority", "financial"))
            if len({tuple(doc[key][1:]) for key in ("registry", "authority", "financial")}) != 3:
                raise ValueError(_ERROR)
            for path in result:
                if root.is_relative_to(path.parent) or path.parent.is_relative_to(root):
                    raise ValueError(_ERROR)
            return result

        registry, authority, financial = paths()
        enrollment = (1, identity[0], identity[1], str(authority), identity[2],
                      str(financial), *doc["financial"][1:])

        def read_registry(db):
            row = _read(db, identity, require_terminal=True)
            _require_enrollment(row, enrollment)
            if row[9:11] != (revision, commitment):
                raise ValueError(_ERROR)
            return row

        def read_authority(db):
            return _read_locked(db, identity[0], identity[1], 0)

        def read_financial(db):
            # Authenticate the catalog against the independently retained
            # pin BEFORE querying any financial table. Never accept a catalog
            # or digest supplied by a request or regenerated from this store.
            catalog = _catalog(db)
            encoded = json.dumps(catalog, ensure_ascii=True, separators=(",", ":"),
                                 allow_nan=False).encode("ascii")
            if not compare_digest(sha256(encoded).hexdigest(), catalog_pin):
                raise ValueError(_ERROR)
            history = _v2_history_locked(db, catalog)
            if (len(history) != revision or any(row.scope[:3] != identity for row in history)
                    or not compare_digest(_financial_state_commitment_locked(db, catalog),
                                          commitment)):
                raise ValueError(_ERROR)
            return commitment

        # Separate read transactions, repeated to reject observed changes.
        # They are NOT a cross-store atomic snapshot; no status permits work.
        # Do not erase observed PENDING/LOSS because financial content is
        # unavailable or ambiguous; only a marker-free predecessor is checked.
        a = _observe(authority, read_authority)
        r = _observe(registry, read_registry)
        clean = a[1] == "CLEAR" and r[5] is None and r[11] is None
        if clean:
            _observe(financial, read_financial)
        if (a != _observe(authority, read_authority)
                or r != _observe(registry, read_registry)
                or paths() != (registry, authority, financial)):
            raise ValueError(_ERROR)
        if r[5] is not None:
            if a != (1, "PENDING", r[5]):
                raise ValueError(_ERROR)
            return _report("REGISTRY_VETO_OBSERVED")
        if a[1] == "PENDING":
            return _report("AUTHORITY_PENDING_QUARANTINE")
        if r[11] is not None:
            return _report("REGISTRY_PENDING_QUARANTINE")
        _observe(financial, read_financial)
        if paths() != (registry, authority, financial):
            raise ValueError(_ERROR)
        return _report("NO_UNRESOLVED_MARKER_OBSERVED")
    finally:
        os.close(fd)


def read_installed_v2_quarantine_status():
    """Cold status only; malformed/unavailable evidence is never CLEAR."""
    try:
        return _read_status(_configured_root())
    except Exception:
        return _report("UNVERIFIED")


def main():
    report = (read_installed_v2_quarantine_status() if len(sys.argv) == 1
              else _report("UNVERIFIED"))
    print(json.dumps(report, sort_keys=True))
    # All outcomes remain non-admitting, including clean observations.
    return 2 if report["status"] == "UNVERIFIED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
