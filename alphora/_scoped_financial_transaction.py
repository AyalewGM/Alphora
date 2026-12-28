"""Opt-in SQL write-set fence for trusted local financial callbacks.

Not a sandbox: exclusively owned connection, trusted Python, UDFs and schema.
No authorizer/progress-handler replacement, connection escape, external I/O
or other connections.
The existing transaction seam is unchanged; this is not runtime authorization.
"""
from contextlib import contextmanager
import sqlite3

from ._financial_transaction import FinancialTransactionError, _financial_write

_READ = frozenset((sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT,
                   sqlite3.SQLITE_RECURSIVE))
_DML = frozenset((sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE,
                  sqlite3.SQLITE_DELETE))


class _SqlScope:
    def __init__(self, db):
        self.db = db
        self.allowed = frozenset()
        self.owner = True
        self.denied = False

    def authorize(self, action, arg1, arg2, database, source):
        if action in _READ:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and arg2 != "load_extension":
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and arg2 is None and arg1 in (
                "database_list", "user_version"):
            return sqlite3.SQLITE_OK
        # Explicit main-schema, argument-free integrity/catalog reads only.
        # Do not broaden this to PRAGMA setters or arbitrary schema names.
        if (action == sqlite3.SQLITE_PRAGMA and arg2 is None
                and database == "main" and arg1 in (
                    "application_id", "foreign_key_check", "integrity_check")):
            return sqlite3.SQLITE_OK
        if (action == sqlite3.SQLITE_TRANSACTION and self.owner
                and arg1 in ("BEGIN", "COMMIT", "ROLLBACK")):
            return sqlite3.SQLITE_OK
        if (action in _DML and database == "main" and source is None
                and arg1 in self.allowed and not self.denied
                and self.db.in_transaction):
            return sqlite3.SQLITE_OK
        self.denied = True
        return sqlite3.SQLITE_DENY

    def progress(self):
        # An ON CONFLICT ROLLBACK can end the transaction without an
        # authorizer event. Check at each VM instruction, including cached
        # DML that no longer goes through prepare-time authorization.
        if not self.owner and (self.denied or not self.db.in_transaction):
            self.denied = True
            return 1
        return 0

    def require_clean(self):
        if not self.db.in_transaction:
            self.denied = True
        if self.denied:
            raise FinancialTransactionError("FINANCIAL_SQL_SCOPE_VIOLATION")

    @contextmanager
    def scope(self, tables=()):
        previous = self.owner, self.allowed
        self.owner = False
        self.allowed = frozenset(tables)
        # Reauthorize cached prepared statements at every scope boundary.
        # Failed acknowledgement is not proof the callback was not installed.
        failure = None
        try:
            try:
                self.db.set_authorizer(self.authorize)
            except BaseException:
                self.denied = True
                raise
            try:
                self.require_clean()
                yield
                self.require_clean()
            except sqlite3.DatabaseError:
                # Normalize a guard-caused interrupt to the existing owner error.
                # Preserve ordinary SQLite exceptions when the guard is clean.
                self.require_clean()
                raise
        except BaseException as original:
            failure = original
            raise
        finally:
            self.owner, self.allowed = previous
            try:
                self.db.set_authorizer(self.authorize)
            except BaseException as restoration:
                self.denied = True
                if failure is None:
                    raise
                failure.add_note(f"Financial SQL scope restoration failed: {restoration!r}")

    def call(self, tables, fn, *args, **kwargs):
        with self.scope(tables):
            return fn(*args, **kwargs)


class _ScopedFinancialWrite:
    def __init__(self, tx, guard, tables, registered_snapshots=None, *, commit_fence=None):
        self._tx, self._guard, self._tables = tx, guard, tables
        self._commit_fence = commit_fence
        self._registered_snapshots = dict(registered_snapshots or {})
        self._final_checks = []

    def require_at_commit(self, operation, *args, **kwargs):
        """Register a trusted read-only invariant for the end of this owner.

        Check immediately as well as after all caller writes, before COMMIT.
        Capture immutable arguments; callbacks must raise on mismatch.
        This is not a protected operation registry or runtime authority.
        """
        self.check(operation, *args, **kwargs)
        self._final_checks.append((operation, args, kwargs))

    def _verify_final_checks(self):
        for operation, args, kwargs in tuple(self._final_checks):
            self.check(operation, *args, **kwargs)

    def check(self, operation, *args, **kwargs):
        return self._tx.check(self._guard.call, (), operation, *args, **kwargs)

    def apply(self, component, operation, *args, **kwargs):
        return self._tx.apply(component, self._guard.call,
                              self._tables.get(component, ()),
                              operation, *args, **kwargs)


@contextmanager
def _scoped_financial_write(db, snapshots, write_tables, *, commit_fence=None,
                            capacity_catalog=None, capacity_admission_pins=None):
    """Allow only explicitly registered main-table DML per component.

    Snapshots, comparisons and the caller between apply operations are
    read-only. DDL, PRAGMA writes, savepoints, transaction-control callbacks,
    attached-db writes, trigger writes and unregistered writes are denied.
    A caught denial or implicit rollback poisons the transaction. The
    connection must not have a preexisting authorizer or progress handler.
    The per-instruction progress fence is intentionally conservative and
    may be expensive; schema and callback trust remain mandatory.
    An explicit restricted V3 fence is forwarded to the same transaction
    owner; this does not authenticate or activate operational admission.
    A capacity-bearing catalog additionally requires the independently pinned
    catalog and mandatory entry/commit checks; omission cannot opt out.
    Capacity admission pins are (prior, successor) complete independently
    classified admission receipt tuples. The owner authenticates these pins;
    this experimental seam does not derive operation kind from local labels.
    This covers only the scoped writer, not legacy/raw SQL or enrollment.
    """
    if db.in_transaction:
        raise FinancialTransactionError("NESTED_FINANCIAL_TRANSACTION")
    if set(snapshots) != set(write_tables) or not snapshots:
        raise ValueError("FINANCIAL_WRITE_TABLES_REQUIRED")
    tables = {}
    seen = set()
    for component, names in write_tables.items():
        if isinstance(names, str):
            raise ValueError("INVALID_FINANCIAL_WRITE_TABLES")
        names = frozenset(names)
        if (any(type(name) is not str or not name or name.lower().startswith("sqlite_")
                for name in names) or seen.intersection(n.lower() for n in names)):
            raise ValueError("INVALID_FINANCIAL_WRITE_TABLES")
        seen.update(n.lower() for n in names)
        tables[component] = names
    guard = _SqlScope(db)
    registered = dict(snapshots)
    wrapped = {name: (lambda read=read: guard.call((), read))
               for name, read in registered.items()}
    try:
        db.set_authorizer(guard.authorize)
        db.set_progress_handler(guard.progress, 1)
        with _financial_write(db, wrapped, commit_fence=commit_fence) as tx:
            with guard.scope():
                scoped = _ScopedFinancialWrite(
                    tx, guard, tables, registered, commit_fence=commit_fence)
                from ._financial_capacity_reservation import (
                    _require_capacity_participation_locked,
                    _require_admission_participation_locked,
                    _require_reserved_capacity_locked,
                )
                capacity_present = scoped.check(
                    _require_capacity_participation_locked, db, capacity_catalog)
                if capacity_present:
                    if (type(capacity_admission_pins) is not tuple
                            or len(capacity_admission_pins) != 2):
                        raise ValueError("FINANCIAL_CAPACITY_RESERVATION_UNVERIFIED")
                    before, after = capacity_admission_pins
                    if (type(before) is not tuple or type(after) is not tuple
                            or after[:len(before)] != before):
                        raise ValueError("FINANCIAL_CAPACITY_RESERVATION_UNVERIFIED")
                    scoped.check(_require_admission_participation_locked,
                                 db, capacity_catalog, before)
                    scoped.require_at_commit(
                        _require_reserved_capacity_locked, db, capacity_catalog)
                elif capacity_admission_pins is not None:
                    raise ValueError("FINANCIAL_CAPACITY_RESERVATION_UNVERIFIED")
                yield scoped
                scoped._verify_final_checks()
                if capacity_present:
                    scoped.check(_require_admission_participation_locked,
                                 db, capacity_catalog, after)
    except BaseException as original:
        # The common owner may have closed the connection. Attempt both
        # removals without replacing the initiating error.
        _clear_handlers(db, original)
        raise
    else:
        _clear_handlers(db)


def _clear_handlers(db, original=None):
    """Attempt both removals; preserve the first active failure."""
    failure = original
    for remove in (lambda: db.set_progress_handler(None, 0),
                   lambda: db.set_authorizer(None)):
        try:
            remove()
        except BaseException as cleanup:
            if failure is None:
                failure = cleanup
            else:
                failure.add_note(f"Financial SQL handler cleanup failed: {cleanup!r}")
    if original is None and failure is not None:
        raise failure
