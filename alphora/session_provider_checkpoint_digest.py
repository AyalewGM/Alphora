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
    if schema != expected_schema or any(
            row[0] not in ("table", "index") for row in schema):
        raise ValueError("PROVIDER_CHECKPOINT_SCHEMA_MISMATCH")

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
    return hashlib.sha256(_canonical([
        "alphora.sqlite-provider-checkpoint.v1", version, schema,
        rows_by_table])).hexdigest()
