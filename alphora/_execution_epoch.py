"""One-shot execution epoch prototype on the existing registry, not runtime authority.

Requires independently protected registry continuity. A fresh process must
never resume an ACTIVE epoch; no reset, expiry, migration or recovery API.
The common financial owner must eventually consume this prerequisite, not
the legacy v1 registry. No adapter calls, dispatch or settlement here.
"""
from contextlib import closing, contextmanager
from pathlib import Path
import os
import threading
import uuid

from ._independent_veto_prepare import (
    _ERROR, _identity, _open, _prepare_registered_veto, _registered_clear_scope,
)
from ._registered_veto_registry import _arguments, _authority_path

_EPOCH_DDL = """CREATE TABLE veto_registry_v2 (
    id INTEGER PRIMARY KEY CHECK (id=1),
    portfolio TEXT NOT NULL,
    authority TEXT NOT NULL,
    authority_path TEXT NOT NULL,
    epoch TEXT,
    veto TEXT,
    CHECK (veto IS NULL OR epoch IS NOT NULL)
)"""


def _epoch_row(db, portfolio, authority):
    if not db.in_transaction:
        raise ValueError(_ERROR)
    if db.execute("SELECT type,name,tbl_name,sql FROM main.sqlite_master "
                  "ORDER BY name").fetchall() != [
                      ("table", "veto_registry_v2", "veto_registry_v2", _EPOCH_DDL)]:
        raise ValueError(_ERROR)
    rows = db.execute("SELECT id,portfolio,authority,authority_path,epoch,veto "
                      "FROM main.veto_registry_v2").fetchall()
    if len(rows) != 1 or rows[0][:3] != (1, portfolio, authority):
        raise ValueError(_ERROR)
    _, _, _, raw, epoch, veto = rows[0]
    if (type(raw) is not str or not raw or not os.path.isabs(raw)
            or os.path.normpath(raw) != raw):
        raise ValueError(_ERROR)
    if epoch is not None:
        _identity(epoch)
    if veto is not None:
        if epoch is None:
            raise ValueError(_ERROR)
        _identity(veto)
    return Path(raw), epoch, veto


def _activate_epoch(registry, *, portfolio, authority):
    """Commit exclusive one-shot ownership before any positive scope."""
    registry, portfolio, authority = _arguments(registry, portfolio, authority)
    token = uuid.uuid4().hex
    with closing(_open(registry)) as db:
        db.execute("BEGIN IMMEDIATE")
        path, prior, veto = _epoch_row(db, portfolio, authority)
        if prior is not None or veto is not None:
            raise ValueError(_ERROR)
        # A newly claimed epoch must start with verified local CLEAR.
        with _registered_clear_scope(_authority_path(path, registry),
                                     portfolio=portfolio, authority=authority,
                                     minimum_generation=0):
            before = db.total_changes
            changed = db.execute("UPDATE main.veto_registry_v2 SET epoch=? "
                                 "WHERE id=1 AND epoch IS NULL AND veto IS NULL",
                                 (token,))
            if (changed.rowcount != 1 or db.total_changes - before != 1
                    or _epoch_row(db, portfolio, authority) != (path, token, None)):
                raise ValueError(_ERROR)
            db.commit()
    # Unknown commit outcome raises and hands out no owner. If committed, a
    # subsequent process must refuse activation, even if no veto was written.
    with closing(_open(registry)) as db:
        db.execute("BEGIN IMMEDIATE")
        if _epoch_row(db, portfolio, authority) != (path, token, None):
            raise ValueError(_ERROR)
    return _ActiveEpoch(registry, portfolio, authority, path, token)


class _ActiveEpoch:
    """Private in-process prerequisite; not an authentication boundary."""

    def __init__(self, registry, portfolio, authority, path, token):
        self._registry = registry
        self._portfolio = portfolio
        self._authority = authority
        self._path = path
        self._token = token
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._poisoned = threading.Event()
        # Retained only in this one-shot owner, under clear_scope's lock.
        # First-use continuity is not independent enrollment or recovery.
        self._financial_continuity = None

    def _check(self):
        if self._pid != os.getpid() or self._poisoned.is_set():
            raise ValueError(_ERROR)

    @contextmanager
    def clear_scope(self):
        """Hold registry then local lock around a local admission prerequisite.

        Overlap, uncertainty or exception poisons this owner permanently.
        The caller must not dispatch or commit work outside a common owner.
        """
        self._check()
        if not self._lock.acquire(blocking=False):
            self._poisoned.set()
            raise ValueError(_ERROR)
        try:
            self._check()
            with closing(_open(self._registry)) as db:
                db.execute("BEGIN IMMEDIATE")
                expected = (self._path, self._token, None)
                if _epoch_row(db, self._portfolio, self._authority) != expected:
                    raise ValueError(_ERROR)
                with _registered_clear_scope(
                    _authority_path(self._path, self._registry),
                    portfolio=self._portfolio, authority=self._authority,
                    minimum_generation=0,
                ):
                    self._check()
                    yield
                    self._check()
                    if _epoch_row(db, self._portfolio, self._authority) != expected:
                        raise ValueError(_ERROR)
        except BaseException:
            self._poisoned.set()
            raise
        finally:
            self._lock.release()

    def prepare_veto(self, token):
        """Poison this owner even if the registry cannot persist the veto.

        A cold process cannot acquire the already-committed epoch. No retry
        clears poison, and no recovery or next-session authority is granted.
        """
        if self._pid != os.getpid():
            raise ValueError(_ERROR)
        self._poisoned.set()
        token = _identity(token)
        if not self._lock.acquire(blocking=False):
            raise ValueError(_ERROR)
        try:
            with closing(_open(self._registry)) as db:
                db.execute("BEGIN IMMEDIATE")
                prior = _epoch_row(db, self._portfolio, self._authority)
                expected = (self._path, self._token, token)
                if prior == (self._path, self._token, None):
                    before = db.total_changes
                    changed = db.execute("UPDATE main.veto_registry_v2 SET veto=? "
                                         "WHERE id=1 AND epoch=? AND veto IS NULL",
                                         (token, self._token))
                    if changed.rowcount != 1 or db.total_changes - before != 1:
                        raise ValueError(_ERROR)
                elif prior != expected:
                    raise ValueError(_ERROR)
                if _epoch_row(db, self._portfolio, self._authority) != expected:
                    raise ValueError(_ERROR)
                db.commit()
            with closing(_open(self._registry)) as db:
                db.execute("BEGIN IMMEDIATE")
                if _epoch_row(db, self._portfolio, self._authority) != expected:
                    raise ValueError(_ERROR)
                return _prepare_registered_veto(
                    _authority_path(self._path, self._registry),
                    portfolio=self._portfolio, authority=self._authority,
                    minimum_generation=0, token=token,
                )
        finally:
            self._lock.release()
