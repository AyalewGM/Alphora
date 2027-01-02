"""Explicit one-shot launcher for the enrolled OFFLINE genesis fixture.

The owner provisions a private, canonical directory outside the financial
backup/restore set, containing manifest.sha256 (64 lowercase hex + newline).
It must be separately retained across restart/restore. The retirement marker
is NOT a financial veto store: it only makes this enrollment single-use.
Trust-root rollback, arbitrary Python access and hostile OS owners are out of
scope. No automatic re-enrollment, recovery, dispatch or rollover.
"""
import os
from pathlib import Path
import stat

from ._enrolled_synthetic_fixture import (
    _ERROR, _file_pin, _load_manifest, _run_enrolled_first_fixture,
)


def _owned(info):
    return info.st_uid == os.geteuid() and not info.st_mode & 0o022


def _retire_enrollment(raw, trust_root):
    """Retire before any financial observation; never remove a marker on error."""
    # POSIX directory fsync and exclusive creation are required. Unsupported
    # platforms/filesystems fail closed, with no best-effort fallback.
    try:
        root = Path(trust_root)
        if not root.is_absolute() or root.resolve(strict=True) != root:
            raise ValueError(_ERROR)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not _owned(os.fstat(fd)):
                raise ValueError(_ERROR)
            pin = os.open("manifest.sha256", os.O_RDONLY | os.O_NOFOLLOW |
                          os.O_NONBLOCK, dir_fd=fd)
            try:
                info = os.fstat(pin)
                if (not stat.S_ISREG(info.st_mode) or not _owned(info)
                        or info.st_nlink != 1 or info.st_size != 65):
                    raise ValueError(_ERROR)
                with os.fdopen(os.dup(pin), "rb") as stream:
                    digest_bytes = stream.read(66)
            finally:
                os.close(pin)
            if len(digest_bytes) != 65 or digest_bytes[-1:] != b"\n":
                raise ValueError(_ERROR)
            digest = digest_bytes[:-1].decode("ascii")
            doc = _load_manifest(raw, digest)
            paths = [_file_pin(doc["registry"]), _file_pin(doc["authority"]),
                     _file_pin(doc["row"][6:9])]
            for path in paths:
                # Do not keep the trust root within any candidate store
                # directory, or vice versa. Owner still controls backups.
                if root.is_relative_to(path.parent) or path.parent.is_relative_to(root):
                    raise ValueError(_ERROR)

            retired = os.open("retired", os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                              os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                if os.write(retired, digest_bytes) != len(digest_bytes):
                    raise ValueError(_ERROR)
                os.fsync(retired)
            finally:
                os.close(retired)
            # Do not invoke the fixture until the directory entry is durable.
            os.fsync(fd)
            return digest
        finally:
            os.close(fd)
    except (OSError, UnicodeError, TypeError, AttributeError, RuntimeError) as exc:
        raise ValueError(_ERROR) from exc


def launch_enrolled_first_fixture(raw, *, trust_root):
    """Owner-invoked synthetic admission; any attempted execution retires it.

    Even if admission fails or its acknowledgement is lost, do not retry
    using this root. Reopening the financial DB is not a new authorization.
    This is not the installed trading runner or a settlement/recovery API.
    """
    digest = _retire_enrollment(raw, trust_root)
    return _run_enrolled_first_fixture(raw, trusted_digest=digest)
