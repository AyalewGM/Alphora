"""Inert preflight for an exclusively owned local financial SQLite connection.

Call before BEGIN and before installing any SQL scope. No journal conversion,
connection creation, migration, runtime authorization or broker access.
"""
import sqlite3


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
