"""Experimental independent veto preparation primitive, not runtime authority.

This private component assumes a separately provisioned, trusted authority
store outside the book rollback domain. It never creates, releases or repairs
that store. PENDING is a one-way veto in this slice. A CLEAR observation is
not admission permission. Production registration, rollback-resistant identity,
cross-store ownership/fencing and verified finalization are still required.
"""
from contextlib import closing, contextmanager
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
# V2 is an explicitly provisioned identity-bound store, never migrated from V1.
_REGISTERED_DDL = _DDL.replace("veto_prepare_v1", "veto_prepare_v2").replace(
    "portfolio TEXT NOT NULL,", "portfolio TEXT NOT NULL,\n    authority TEXT NOT NULL,")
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


def _read_locked(db, portfolio, authority=None, minimum_generation=0):
    if not db.in_transaction:
        raise ValueError(_ERROR)
    table, ddl = (("veto_prepare_v1", _DDL) if authority is None else
                  ("veto_prepare_v2", _REGISTERED_DDL))
    if db.execute("SELECT type,name,tbl_name,sql FROM main.sqlite_master "
                  "ORDER BY name").fetchall() != [("table", table, table, ddl)]:
        raise ValueError(_ERROR)
    fields = "id,portfolio,generation,state,token"
    if authority is not None:
        fields += ",authority"
    rows = db.execute("SELECT " + fields + " FROM main." + table).fetchall()
    if len(rows) != 1 or rows[0][:2] != (1, portfolio):
        raise ValueError(_ERROR)
    if authority is not None and rows[0][5] != authority:
        raise ValueError(_ERROR)
    _, _, generation, state, token = rows[0][:5]
    if type(generation) is not int or generation < minimum_generation:
        raise ValueError(_ERROR)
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
    return _prepare(path, portfolio=_identity(portfolio), token=_identity(token))


def _prepare(path, *, portfolio, token, authority=None, minimum_generation=0):
    table = "veto_prepare_v1" if authority is None else "veto_prepare_v2"
    expected = (1, "PENDING", token)
    with closing(_open(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        prior = _read_locked(db, portfolio, authority, minimum_generation)
        if prior == expected:
            db.commit()
            return expected
        if prior != (0, "CLEAR", None):
            raise ValueError(_ERROR)
        before = db.total_changes
        cursor = db.execute("UPDATE main." + table + " "
                            "SET generation=1,state='PENDING',token=? "
                            "WHERE id=1 AND generation=0 AND state='CLEAR' "
                            "AND token IS NULL", (token,))
        if (cursor.rowcount != 1 or db.total_changes - before != 1
                or _read_locked(db, portfolio, authority, minimum_generation) != expected):
            raise ValueError(_ERROR)
        db.commit()
    # Separate observation is evidence of a committed preparation, not
    # evidence that a later financial transaction has committed.
    with closing(_open(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        if _read_locked(db, portfolio, authority, minimum_generation) != expected:
            raise ValueError(_ERROR)
    return expected


def _registered_arguments(portfolio, authority, minimum_generation):
    # These values must originate from the trusted registry, NOT the store
    # being checked or an API/user-supplied claim. No registry is implemented.
    portfolio, authority = _identity(portfolio), _identity(authority)
    if (portfolio == authority or type(minimum_generation) is not int
            or minimum_generation not in (0, 1)):
        raise ValueError(_ERROR)
    return portfolio, authority


def _prepare_registered_veto(path, *, portfolio, authority, minimum_generation, token):
    """Prepare the same one-way veto against an explicitly pinned V2 identity."""
    portfolio, authority = _registered_arguments(portfolio, authority, minimum_generation)
    return _prepare(path, portfolio=portfolio, authority=authority,
                    minimum_generation=minimum_generation, token=_identity(token))


@contextmanager
def _registered_clear_scope(path, *, portfolio, authority, minimum_generation):
    """Serialize trusted local admission work with preparation on ONE store.

    A positive scope is only one prerequisite, never permission to dispatch.
    The caller must keep the scope around the complete local admission
    transaction, use the common financial owner, and perform no adapter I/O.
    All admission and preparation paths must use the same registered store.
    No creation, release, migration, external registry or rollback witness is
    provided here. Path replacement / simultaneous restore is out of scope;
    callers must independently guarantee registry and storage continuity.
    """
    portfolio, authority = _registered_arguments(portfolio, authority, minimum_generation)
    with closing(_open(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        if _read_locked(db, portfolio, authority, minimum_generation) != (0, "CLEAR", None):
            raise ValueError(_ERROR)
        # No connection is exposed to the caller. Closing releases the lock
        # with rollback; there are no writes to the authority in this scope.
        yield
        if _read_locked(db, portfolio, authority, minimum_generation) != (0, "CLEAR", None):
            raise ValueError(_ERROR)
