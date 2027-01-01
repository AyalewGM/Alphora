"""Registry-first one-way veto prototype, NOT a production authority.

Assumes a deployment-selected registry protected against rollback and
replacement outside the book/authority restoration domain. This module
does not establish that trust. No provisioning, clearance or dispatch.
"""
from contextlib import closing, contextmanager
from pathlib import Path
import os

from ._independent_veto_prepare import (
    _ERROR, _identity, _open, _prepare_registered_veto, _registered_clear_scope,
)

_REGISTRY_DDL = """CREATE TABLE veto_registry_v1 (
    id INTEGER PRIMARY KEY CHECK (id=1),
    portfolio TEXT NOT NULL,
    authority TEXT NOT NULL,
    authority_path TEXT NOT NULL,
    generation INTEGER NOT NULL,
    token TEXT,
    CHECK ((generation=0 AND token IS NULL)
        OR (generation=1 AND token IS NOT NULL))
)"""


def _row(db, portfolio, authority):
    if not db.in_transaction:
        raise ValueError(_ERROR)
    if db.execute("SELECT type,name,tbl_name,sql FROM main.sqlite_master "
                  "ORDER BY name").fetchall() != [
                      ("table", "veto_registry_v1", "veto_registry_v1", _REGISTRY_DDL)]:
        raise ValueError(_ERROR)
    rows = db.execute("SELECT id,portfolio,authority,authority_path,generation,token "
                      "FROM main.veto_registry_v1").fetchall()
    if len(rows) != 1 or rows[0][:3] != (1, portfolio, authority):
        raise ValueError(_ERROR)
    _, _, _, raw, generation, token = rows[0]
    if type(raw) is not str or not raw or not os.path.isabs(raw) or os.path.normpath(raw) != raw:
        raise ValueError(_ERROR)
    if type(generation) is not int or generation not in (0, 1):
        raise ValueError(_ERROR)
    if generation == 0:
        if token is not None:
            raise ValueError(_ERROR)
    else:
        _identity(token)
    # Deliberately don't require authority availability to pre-arm registry.
    return Path(raw), generation, token


def _authority_path(path, registry):
    if path.resolve(strict=True) != path or path.samefile(registry):
        raise ValueError(_ERROR)
    return path


def _arguments(registry, portfolio, authority):
    portfolio, authority = _identity(portfolio), _identity(authority)
    if portfolio == authority:
        raise ValueError(_ERROR)
    return Path(registry).resolve(strict=True), portfolio, authority


@contextmanager
def _registry_clear_scope(registry, *, portfolio, authority):
    """Registry then authority lock; only a local admission prerequisite."""
    registry, portfolio, authority = _arguments(registry, portfolio, authority)
    with closing(_open(registry)) as db:
        db.execute("BEGIN IMMEDIATE")
        row = _row(db, portfolio, authority)
        path, generation, _ = row
        if generation != 0:
            raise ValueError(_ERROR)
        with _registered_clear_scope(_authority_path(path, registry),
                                     portfolio=portfolio, authority=authority,
                                     minimum_generation=generation):
            yield
            if _row(db, portfolio, authority) != row:
                raise ValueError(_ERROR)


def _registry_prepare(registry, *, portfolio, authority, token):
    """Commit one-way registry veto before attempting local preparation."""
    registry, portfolio, authority = _arguments(registry, portfolio, authority)
    token = _identity(token)
    with closing(_open(registry)) as db:
        db.execute("BEGIN IMMEDIATE")
        path, generation, prior_token = _row(db, portfolio, authority)
        if generation == 0:
            before = db.total_changes
            cursor = db.execute("UPDATE main.veto_registry_v1 SET generation=1,token=? "
                                "WHERE id=1 AND generation=0 AND token IS NULL", (token,))
            if (cursor.rowcount != 1 or db.total_changes - before != 1
                    or _row(db, portfolio, authority) != (path, 1, token)):
                raise ValueError(_ERROR)
        elif prior_token != token:
            raise ValueError(_ERROR)
        db.commit()
    # Failure/crash from this point cannot clear a committed registry veto.
    with closing(_open(registry)) as db:
        db.execute("BEGIN IMMEDIATE")
        if _row(db, portfolio, authority) != (path, 1, token):
            raise ValueError(_ERROR)
        # Local generation zero is allowed for exact-token catch-up only.
        return _prepare_registered_veto(_authority_path(path, registry),
                                        portfolio=portfolio, authority=authority,
                                        minimum_generation=0, token=token)
