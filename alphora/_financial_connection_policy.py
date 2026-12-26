"""Inert preflight for an exclusively owned local financial SQLite connection.

Call before BEGIN and before installing any SQL scope. No journal conversion,
store creation, migration, runtime authorization or broker access.
"""
from contextlib import contextmanager
from pathlib import Path
import os
import sqlite3
import stat


class FinancialConnectionPolicyError(RuntimeError):
    """Connection cannot meet the proposed financial-owner policy."""


def verify_financial_connection(db):
    """Reject unsafe settings; never silently repair or change the connection."""
    if db.in_transaction:
        raise FinancialConnectionPolicyError("FINANCIAL_CONNECTION_ALREADY_IN_TRANSACTION")
    try:
        databases = db.execute("PRAGMA database_list").fetchall()
        if (len(databases) != 1 or databases[0][1] != "main"
                or not databases[0][2]):
            raise FinancialConnectionPolicyError("FINANCIAL_CONNECTION_NOT_EXCLUSIVE_FILE")
        settings = (
            ("foreign_keys", (1,)),
            ("recursive_triggers", (1,)),
            ("ignore_check_constraints", (0,)),
            ("writable_schema", (0,)),
            ("query_only", (0,)),
            # Reading journal_mode can reset the deferred-FK flag in autocommit.
            ("defer_foreign_keys", (0,)),
            ("main.journal_mode", ("delete", "wal")),
            ("main.synchronous", (2, 3)),
        )
        for name, allowed in settings:
            row = db.execute("PRAGMA " + name).fetchone()
            if row is None or row[0] not in allowed:
                raise FinancialConnectionPolicyError("FINANCIAL_CONNECTION_UNSAFE:" + name)
    except sqlite3.DatabaseError as exc:
        raise FinancialConnectionPolicyError("FINANCIAL_CONNECTION_UNVERIFIABLE") from exc


@contextmanager
def _open_enrolled_financial_connection(path, *, device, inode):
    """Open an existing owner-pinned file, never a caller's SQLite handle.

    Pins must come from independent trusted enrollment, not the target or a
    request. This only establishes a canonical fresh connection in a trusted
    directory; it is not enrollment, a continuity witness, a write-success
    guarantee or permission to mutate. The owner must enforce registry fencing,
    exact state evidence and uncertain-outcome recovery separately.
    """
    error = "FINANCIAL_OWNER_STORE_UNVERIFIED"
    if (type(path) is not str or not os.path.isabs(path)
            or os.path.normpath(path) != path or "\x00" in path
            or type(device) is not int or device < 0
            or type(inode) is not int or inode <= 0):
        raise FinancialConnectionPolicyError(error)
    target = Path(path)

    def check_identity():
        try:
            if target.resolve(strict=True) != target:
                raise FinancialConnectionPolicyError(error)
            info = target.stat()
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (device, inode):
                raise FinancialConnectionPolicyError(error)
        except (OSError, RuntimeError) as exc:
            raise FinancialConnectionPolicyError(error) from exc

    check_identity()
    # Generate the URI ourselves: no immutable, nolock, VFS or create options.
    try:
        db = sqlite3.connect(target.as_uri() + "?mode=rw", uri=True,
                             timeout=5, isolation_level=None)
    except sqlite3.DatabaseError as exc:
        raise FinancialConnectionPolicyError(error) from exc
    try:
        for setting in ("foreign_keys=ON", "recursive_triggers=ON",
                        "ignore_check_constraints=OFF", "synchronous=FULL",
                        "trusted_schema=OFF"):
            db.execute("PRAGMA " + setting)
        verify_financial_connection(db)
        if (db.execute("PRAGMA trusted_schema").fetchone() != (0,)
                or db.execute("PRAGMA database_list").fetchall() != [(0, "main", path)]):
            raise FinancialConnectionPolicyError(error)
        check_identity()
        yield db
    finally:
        # Closing rolls back any open transaction, never commits on exit.
        db.close()
