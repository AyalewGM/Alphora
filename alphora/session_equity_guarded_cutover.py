"""Offline guarded equity schema cutover primitives (#42).

Not an authority, runtime admission, durable migration executor, or transaction owner.
Run only on an isolated offline copy under a caller-owned serialized writer.
The expected predecessor digest and both schema pins must be retained outside
the candidate restore domain. No authority confirmation or durable cutover is
performed here; the caller must roll back its outer transaction on any error.
"""
from .session_equity import SessionEquityCheckpoint
from .session_provider_checkpoint_digest import (
    _EQUITY_WITNESS_DEFINITIONS, _GUARDED_WITNESS_DEFINITIONS,
    equity_witness_checkpoint_digest, guarded_equity_witness_checkpoint_digest,
)


def _require_cutover_durability(db):
    # A matching logical digest says nothing about rollback or crash safety.
    # Check before any DDL; the caller must retain control of the connection.
    if (db.execute("PRAGMA main.journal_mode").fetchone()
            not in (("delete",), ("truncate",), ("persist",), ("wal",))
            or db.execute("PRAGMA main.synchronous").fetchone()
            not in ((2,), (3,))):
        raise ValueError("EQUITY_CUTOVER_DURABILITY")


def rehearse_guarded_equity_cutover(db, *, predecessor_schema,
                                    predecessor_digest, successor_schema):
    """Compute a candidate v2 digest, always rolling back the three guard DDLs.

    The caller owns the outer transaction and independent authority. Never use
    the returned digest to clear an authority ticket or admit a legacy book.
    The full predecessor digest is rechecked after rollback.
    """
    _require_cutover_durability(db)
    before = equity_witness_checkpoint_digest(
        db, expected_schema=predecessor_schema)
    if type(predecessor_digest) is not str or before != predecessor_digest:
        raise ValueError("EQUITY_CUTOVER_PREDECESSOR_MISMATCH")
    additions = _GUARDED_WITNESS_DEFINITIONS - _EQUITY_WITNESS_DEFINITIONS
    expected = tuple(sorted((*predecessor_schema, *additions),
                            key=lambda row: (row[0], row[1])))
    if type(successor_schema) is not tuple or successor_schema != expected:
        raise ValueError("EQUITY_CUTOVER_SUCCESSOR_SCHEMA_MISMATCH")
    checkpoint = SessionEquityCheckpoint(db)
    state = checkpoint.snapshot()
    # The three fixed abort-only trigger definitions are independently pinned
    # in the digest module. No caller-supplied SQL is executed.
    db.execute("SAVEPOINT alphora_guarded_cutover_rehearsal")
    try:
        for row in sorted(additions):
            db.execute(row[3])
        if checkpoint.snapshot() != state:
            raise ValueError("EQUITY_CUTOVER_STATE_CHANGED")
        successor = guarded_equity_witness_checkpoint_digest(
            db, expected_schema=successor_schema)
    finally:
        db.execute("ROLLBACK TO SAVEPOINT alphora_guarded_cutover_rehearsal")
        db.execute("RELEASE SAVEPOINT alphora_guarded_cutover_rehearsal")
    if equity_witness_checkpoint_digest(
            db, expected_schema=predecessor_schema) != before:
        raise ValueError("EQUITY_CUTOVER_ROLLBACK_MISMATCH")
    return successor


def stage_guarded_equity_cutover(db, *, predecessor_schema, predecessor_digest,
                                 successor_schema, successor_digest):
    """Stage only the exact independently pinned successor in an offline copy.

    The trusted caller must already own a serialized writer and retain an
    authenticated pending migration claim outside the restore domain before
    calling. This function does NOT verify that claim or establish ownership.
    No commit, rollback, admission, confirmation, or automatic retry is
    performed. The caller MUST roll back the entire transaction on any error.
    Do not wire this primitive into runtime until the authority protocol and
    mandatory common owner are independently accepted.
    """
    _require_cutover_durability(db)
    before = equity_witness_checkpoint_digest(
        db, expected_schema=predecessor_schema)
    if type(predecessor_digest) is not str or before != predecessor_digest:
        raise ValueError("EQUITY_CUTOVER_PREDECESSOR_MISMATCH")
    additions = _GUARDED_WITNESS_DEFINITIONS - _EQUITY_WITNESS_DEFINITIONS
    expected = tuple(sorted((*predecessor_schema, *additions),
                            key=lambda row: (row[0], row[1])))
    if type(successor_schema) is not tuple or successor_schema != expected:
        raise ValueError("EQUITY_CUTOVER_SUCCESSOR_SCHEMA_MISMATCH")
    if (type(successor_digest) is not str or len(successor_digest) != 64
            or any(c not in "0123456789abcdef" for c in successor_digest)):
        raise ValueError("EQUITY_CUTOVER_SUCCESSOR_DIGEST_INVALID")
    checkpoint = SessionEquityCheckpoint(db)
    state = checkpoint.snapshot()
    for row in sorted(additions):
        db.execute(row[3])
    if checkpoint.snapshot() != state:
        raise ValueError("EQUITY_CUTOVER_STATE_CHANGED")
    actual = guarded_equity_witness_checkpoint_digest(
        db, expected_schema=successor_schema)
    if actual != successor_digest:
        raise ValueError("EQUITY_CUTOVER_SUCCESSOR_DIGEST_MISMATCH")
    return actual
