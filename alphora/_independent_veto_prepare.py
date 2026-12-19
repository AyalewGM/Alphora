"""Experimental independent veto preparation primitive, not runtime authority.

This private component assumes a separately provisioned, trusted authority
store outside the book rollback domain. It never creates, releases or repairs
that store. PENDING is a one-way veto in this slice. A CLEAR observation is
not admission permission. Production registration, rollback-resistant identity,
cross-store ownership/fencing and verified finalization are still required.
"""
from contextlib import closing
from pathlib import Path
import sqlite3

_DDL = """CREATE TABLE veto_prepare_v1 (
    id INTEGER PRIMARY KEY CHECK (id=1),
    portfolio TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation>=0),
    state TEXT NOT NULL CHECK (state IN ('CLEAR','PENDING')),
    token TEXT,
    CHECK ((state='CLEAR' AND generation=0 AND token IS NULL)
        OR (state='PENDING' AND generation=1 AND token IS NOT NULL))
)"""
_ERROR = "INDEPENDENT_VETO_UNVERIFIED"


def _identity(value):
    if (type(value) is not str or not value or len(value) > 128
            or not value.isascii()
            or not all(c.isalnum() or c in "-_" for c in value)):
        raise ValueError(_ERROR)
    return value


def _open(path):
    # No create-on-open; no implicit repair after missing authority evidence.
    uri = Path(path).absolute().as_uri() + "?mode=rw"
    db = sqlite3.connect(uri, uri=True, timeout=1, isolation_level=None)
    try:
        if db.execute("PRAGMA journal_mode").fetchone()[0] not in ("delete", "wal"):
            raise ValueError(_ERROR)
        db.execute("PRAGMA synchronous=EXTRA")
        if db.execute("PRAGMA synchronous").fetchone() != (3,):
            raise ValueError(_ERROR)
        return db
    except BaseException:
        db.close()
        raise


def _read_locked(db, portfolio):
    if not db.in_transaction:
        raise ValueError(_ERROR)
    if db.execute("SELECT type,name,tbl_name,sql FROM main.sqlite_master "
                  "ORDER BY name").fetchall() != [
                      ("table", "veto_prepare_v1", "veto_prepare_v1", _DDL)]:
        raise ValueError(_ERROR)
    rows = db.execute("SELECT id,portfolio,generation,state,token "
                      "FROM main.veto_prepare_v1").fetchall()
    if len(rows) != 1 or rows[0][:2] != (1, portfolio):
        raise ValueError(_ERROR)
    _, _, generation, state, token = rows[0]
    if (generation, state, token) == (0, "CLEAR", None):
        return (generation, state, token)
    if generation == 1 and state == "PENDING":
        _identity(token)
        return (generation, state, token)
    raise ValueError(_ERROR)


def _observe_veto(path, *, portfolio):
    """Return evidence only. Missing, corrupt, busy or mismatched means error."""
    portfolio = _identity(portfolio)
    with closing(_open(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        return _read_locked(db, portfolio)


def _prepare_veto(path, *, portfolio, token):
    """Commit PENDING before any potentially unsafe book publication.

    Exact retries are idempotent. A different token cannot replace the first
    owner. No clear operation exists in this prototype. A caller must not
    touch the book if preparation raises or commit acknowledgement is unknown.
    """
    portfolio, token = _identity(portfolio), _identity(token)
    expected = (1, "PENDING", token)
    with closing(_open(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        prior = _read_locked(db, portfolio)
        if prior == expected:
            db.commit()
            return expected
        if prior != (0, "CLEAR", None):
            raise ValueError(_ERROR)
        before = db.total_changes
        cursor = db.execute("UPDATE main.veto_prepare_v1 "
                            "SET generation=1,state='PENDING',token=? "
                            "WHERE id=1 AND generation=0 AND state='CLEAR' "
                            "AND token IS NULL", (token,))
        if (cursor.rowcount != 1 or db.total_changes - before != 1
                or _read_locked(db, portfolio) != expected):
            raise ValueError(_ERROR)
        db.commit()
    # Separate observation is evidence of a committed preparation, not
    # evidence that a later financial transaction has committed.
    if _observe_veto(path, portfolio=portfolio) != expected:
        raise ValueError(_ERROR)
    return expected
