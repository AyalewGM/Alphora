"""Offline SQLite provider-state digest for checkpoint comparison (#42).

The trusted composition root pins the complete schema and must own a serialized
write transaction from before the first digest until durable commit. This is
not an independent authority, a transaction owner, or a runtime admission gate.
No external credentials, market data, or network access.
"""
import hashlib
import json
import sqlite3


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


def _quote(identifier):
    if type(identifier) is not str or not identifier or "\x00" in identifier:
        raise ValueError("PROVIDER_CHECKPOINT_IDENTIFIER")
    return '"' + identifier.replace('"', '""') + '"'


def _cell(value):
    # No coercion across SQLite storage classes, and no binary float money.
    if value is None:
        return ["null"]
    if type(value) is int:
        return ["integer", str(value)]
    if type(value) is str:
        return ["text", value]
    if type(value) is bytes:
        return ["blob", value.hex()]
    raise ValueError("PROVIDER_CHECKPOINT_STORAGE_CLASS")


def _require_connection_policy(db):
    # These connection-local switches are not part of the logical DB digest.
    # Check at each observation; the exclusive owner must prevent changes
    # between observations, including temporary disable/re-enable sequences.
    for key, expected in (
        ("foreign_keys", 1), ("ignore_check_constraints", 0),
        ("defer_foreign_keys", 0), ("trusted_schema", 0),
        ("query_only", 0), ("writable_schema", 0),
    ):
        if db.execute("PRAGMA " + key).fetchone() != (expected,):
            raise ValueError("PROVIDER_CHECKPOINT_CONNECTION_POLICY:" + key)


# Exact bootstrap witness definitions, pinned in code independently of the
# candidate database. No general-purpose trigger SQL parser or name-only trust.
def _equity_witness_definitions():
    rows = []
    for prefix, table, reason in (
        ("marks", "session_equity_marks", "MARK"),
        ("genesis", "session_equity_genesis", "GENESIS"),
        ("rollovers", "session_equity_rollovers", "ROLLOVER"),
        ("halts", "session_equity_halt_events", "HALT"),
    ):
        for operation in ("UPDATE", "DELETE"):
            name = "session_equity_" + prefix + "_no_" + operation.lower()
            sql = ("CREATE TRIGGER " + name + "\n"
                   "                BEFORE " + operation + " ON " + table + "\n"
                   "                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_"
                   + reason + "'); END")
            rows.append(("trigger", name, table, sql))
    rows.append(("trigger", "session_equity_policy_no_update",
                 "session_equity_checkpoint",
                 "CREATE TRIGGER session_equity_policy_no_update\n"
                 "                BEFORE UPDATE OF policy_json,policy_receipt\n"
                 "                ON session_equity_checkpoint\n"
                 "                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_POLICY'); END"))
    return frozenset(rows)


_EQUITY_WITNESS_DEFINITIONS = _equity_witness_definitions()

# Independent v2 pin; keep the legacy digest contract unchanged.
_GUARDED_WITNESS_DEFINITIONS = _EQUITY_WITNESS_DEFINITIONS | frozenset((
    ("trigger", "session_equity_checkpoint_no_reinsert", "session_equity_checkpoint",
     "CREATE TRIGGER session_equity_checkpoint_no_reinsert\n"
     "                BEFORE INSERT ON session_equity_checkpoint\n"
     "                WHEN EXISTS (SELECT 1 FROM session_equity_checkpoint)\n"
     "                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_CHECKPOINT_SINGLETON'); END"),
    ("trigger", "session_equity_checkpoint_no_delete", "session_equity_checkpoint",
     "CREATE TRIGGER session_equity_checkpoint_no_delete\n"
     "                BEFORE DELETE ON session_equity_checkpoint\n"
     "                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_CHECKPOINT_SINGLETON'); END"),
    ("trigger", "session_equity_checkpoint_no_unhalt", "session_equity_checkpoint",
     "CREATE TRIGGER session_equity_checkpoint_no_unhalt\n"
     "                BEFORE UPDATE OF halted ON session_equity_checkpoint\n"
     "                WHEN OLD.halted=1 AND NEW.halted IS NOT 1\n"
     "                BEGIN SELECT RAISE(ABORT, 'PERSISTED_SAFETY_HALT'); END"),
))


def equity_witness_checkpoint_digest(db, *, expected_schema):
    """Opt-in digest characterization, NOT operational provider admission.

    Only the complete, exact bootstrap abort-only witness family is eligible.
    The independent schema pin and all v1 checks still apply. Recursive
    triggers must be enabled so REPLACE cannot silently bypass delete
    witnesses. This checks point-in-time policy, not exclusive writer control.
    No SQL callback or existing provider transaction owner is authorized to
    execute against this schema by this function. A future owner must enforce
    scoped writes, conflict semantics, authenticated authority and rollback.
    """
    return _provider_checkpoint_digest(db, expected_schema=expected_schema,
                                       equity_witnesses=True)


def guarded_equity_witness_checkpoint_digest(db, *, expected_schema):
    """Versioned fresh-schema digest; not an operational admission gate.

    Reject legacy schemas, even if the caller repins them. Migration and
    external authority transition must be separately authenticated.
    """
    return _provider_checkpoint_digest(db, expected_schema=expected_schema,
                                       equity_witnesses=True, guarded=True)


def provider_checkpoint_digest(db, *, expected_schema):
    """Commit to all ordinary main-table rows, exact schema and version metadata.

    expected_schema is a trusted immutable tuple of (type, name, tbl_name, sql)
    sorted by type/name, independently pinned at provisioning; never derive it
    from the database being admitted. Internal sequence tables count as state.
    Reject attached/temp state, virtual tables, views, triggers and REAL values
    instead of silently omitting them. Rowids are included for rowid tables.
    The owner must prevent writes/DDL outside its lock and must authenticate the
    digest via the independent gate. in_transaction alone does not prove that
    ownership. Configure foreign_keys=ON, trusted_schema=OFF and leave constraint
    bypass/defer, writable_schema and query_only OFF before beginning the write
    transaction. The owner must prohibit changes throughout the transaction;
    these point-in-time checks cannot detect a switch restored before observation.
    This intentionally restricted adapter is not yet wired to any
    operational provider.
    """
    return _provider_checkpoint_digest(db, expected_schema=expected_schema,
                                       equity_witnesses=False)


def _provider_checkpoint_digest(db, *, expected_schema, equity_witnesses, guarded=False):
    if (type(db) is not sqlite3.Connection or not db.in_transaction
            or db.row_factory is not None or db.text_factory is not str
            or type(expected_schema) is not tuple or not expected_schema):
        raise ValueError("PROVIDER_CHECKPOINT_TRANSACTION_REQUIRED")
    databases = db.execute("PRAGMA database_list").fetchall()
    if ([row[1] for row in databases] != ["main"] or not databases[0][2]
            or db.execute("PRAGMA main.writable_schema").fetchone() != (0,)):
        raise ValueError("PROVIDER_CHECKPOINT_MAIN_ONLY")
    _require_connection_policy(db)
    schema = tuple(db.execute(
        "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
        "ORDER BY type COLLATE BINARY,name COLLATE BINARY").fetchall())
    allowed_types = ("table", "index", "trigger") if equity_witnesses else ("table", "index")
    if schema != expected_schema or any(row[0] not in allowed_types for row in schema):
        raise ValueError("PROVIDER_CHECKPOINT_SCHEMA_MISMATCH")
    if equity_witnesses:
        required = (_GUARDED_WITNESS_DEFINITIONS if guarded
                    else _EQUITY_WITNESS_DEFINITIONS)
        if frozenset(row for row in schema if row[0] == "trigger") != required:
            raise ValueError("PROVIDER_CHECKPOINT_EQUITY_WITNESSES")
        if db.execute("PRAGMA recursive_triggers").fetchone() != (1,):
            raise ValueError("PROVIDER_CHECKPOINT_CONNECTION_POLICY:recursive_triggers")

    tables = {row[1] for row in schema if row[0] == "table"}
    listing = [row for row in db.execute("PRAGMA main.table_list")
               if row[1] != "sqlite_schema"]
    if (not tables or {row[1] for row in listing} != tables
            or any(row[0] != "main" or row[2] != "table" for row in listing)):
        raise ValueError("PROVIDER_CHECKPOINT_UNSUPPORTED_TABLE")
    rows_by_table = []
    for _, name, _, _, without_rowid, _ in sorted(listing, key=lambda r: r[1]):
        quoted = _quote(name)
        info = db.execute("PRAGMA main.table_xinfo(" + quoted + ")").fetchall()
        if not info or any(row[6] != 0 for row in info):
            raise ValueError("PROVIDER_CHECKPOINT_UNSUPPORTED_COLUMN")
        names = [row[1] for row in info]
        columns = [_quote(col) for col in names]
        if not without_rowid:
            aliases = {col.lower() for col in names}
            alias = next((x for x in ("_rowid_", "rowid", "oid")
                          if x not in aliases), None)
            if alias is None:
                raise ValueError("PROVIDER_CHECKPOINT_HIDDEN_ROWID")
            columns.insert(0, _quote(alias))
        data = db.execute("SELECT " + ",".join(columns)
                          + " FROM main." + quoted)
        # Canonical typed rows, preserving multiplicity; never rely on scan order.
        rows = sorted(_canonical([_cell(v) for v in row]) for row in data)
        rows_by_table.append([name, names, bool(without_rowid),
                              [row.decode("ascii") for row in rows]])
    version = [db.execute("PRAGMA main." + key).fetchone()[0]
               for key in ("application_id", "user_version")]
    if not db.in_transaction:
        raise ValueError("PROVIDER_CHECKPOINT_TRANSACTION_REQUIRED")
    _require_connection_policy(db)
    if equity_witnesses and db.execute("PRAGMA recursive_triggers").fetchone() != (1,):
        raise ValueError("PROVIDER_CHECKPOINT_CONNECTION_POLICY:recursive_triggers")
    domain = ("alphora.sqlite-equity-witness-checkpoint.v2" if guarded else
              "alphora.sqlite-equity-witness-checkpoint.v1" if equity_witnesses
              else "alphora.sqlite-provider-checkpoint.v1")
    return hashlib.sha256(_canonical([
        domain, version, schema,
        rows_by_table])).hexdigest()
