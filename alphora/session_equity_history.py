"""Inert fingerprint of the session-equity checkpoint and halt history.

This covers the five existing checkpoint tables only, NOT the actual OMS,
cash/positions, venue, fees, pending orders or effective runtime policy.
The identity arguments must come from a future trusted enrollment adapter.
No signature, retention, admission, recovery, activation or state mutation.
"""
import hashlib
import sqlite3

from .session_authority_contract import _canonical, valid_authority_generation
from .session_equity import SessionEquityCheckpoint
from .session_writer_fence import _digest

_TABLES = (
    ("session_equity_checkpoint", "id"),
    ("session_equity_genesis", "id"),
    ("session_equity_marks", "session_id, observation_number"),
    ("session_equity_rollovers", "ordinal"),
    ("session_equity_halt_events", "session_id"),
)
_TRIGGERS = {
    "session_equity_policy_no_update",
    "session_equity_marks_no_update", "session_equity_marks_no_delete",
    "session_equity_genesis_no_update", "session_equity_genesis_no_delete",
    "session_equity_rollovers_no_update", "session_equity_rollovers_no_delete",
    "session_equity_halts_no_update", "session_equity_halts_no_delete",
}


def equity_history_digest(db, *, authority_id, account_digest, generation):
    """Bind exact stored records, including historical halt and mark evidence.

    Read and validate under the checkpoint's existing transaction boundary.
    If called inside an outer transaction the digest describes its tentative
    state; it is never proof of a durable commit. Exact stored text is bound
    intentionally (even equivalent decimal spellings change the fingerprint).
    A future adapter must retain the digest independently and atomically bind
    all settlement state before allowing admission.
    """
    _digest(authority_id)
    _digest(account_digest)
    if not valid_authority_generation(generation):
        raise ValueError("EQUITY_HISTORY_IDENTITY")
    checkpoint = SessionEquityCheckpoint(db)
    names = tuple(table for table, _ in _TABLES)
    placeholders = ",".join("?" for _ in names)
    try:
        with checkpoint._atomic():
            # The checkpoint reader uses unqualified names. Refuse temp
            # shadowing instead of validating one table and hashing another.
            if db.execute(
                    f"SELECT 1 FROM temp.sqlite_master WHERE lower(name) IN "
                    f"({placeholders}) OR lower(tbl_name) IN ({placeholders})",
                    names + names).fetchone() is not None:
                raise ValueError("EQUITY_HISTORY_SCHEMA")
            schema = db.execute(
                f"SELECT type,name,tbl_name,sql FROM main.sqlite_master "
                f"WHERE lower(tbl_name) IN ({placeholders}) ORDER BY type,name",
                names).fetchall()
            if ({row[1] for row in schema if row[0] == "table"} != set(names)
                    or {row[1] for row in schema if row[0] == "trigger"} != _TRIGGERS):
                raise ValueError("EQUITY_HISTORY_SCHEMA")
            checkpoint._read()
            records = []
            for table, order in _TABLES:
                cursor = db.execute(f"SELECT * FROM main.{table} ORDER BY {order}")
                rows = [list(row) for row in cursor.fetchall()]
                if any(type(value) not in (str, int, type(None))
                       for row in rows for value in row):
                    raise ValueError("EQUITY_HISTORY_RECORD")
                records.append([table, [col[0] for col in cursor.description], rows])
            return hashlib.sha256(_canonical([
                "alphora.session-equity-history.v1", authority_id, account_digest,
                generation, [list(row) for row in schema], records,
            ])).hexdigest()
    except (sqlite3.Error, TypeError, ArithmeticError) as exc:
        raise ValueError("EQUITY_HISTORY_INVALID") from exc
