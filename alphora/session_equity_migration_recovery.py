"""Offline recovery observation only (#42); never confirmation or admission.

The trusted composition root must retain pins independently and serialize the
authority and database observations. This function cannot establish ownership
or distinguish staged from durable rows. No writes, retries or fallback.
"""
import hashlib
from pathlib import Path
import sqlite3
from secrets import token_hex

from .session_authority_contract import _canonical
from .session_equity_migration_proof import GuardedMigrationPlan
from .session_provider_checkpoint_digest import (
    equity_witness_checkpoint_digest, guarded_equity_witness_checkpoint_digest,
)
from .session_writer_fence import _digest


def migration_schema_digest(schema):
    if type(schema) is not tuple or not schema or any(
            type(row) is not tuple or len(row) != 4 for row in schema):
        raise ValueError("MIGRATION_RECOVERY_SCHEMA_PIN")
    return hashlib.sha256(_canonical([
        "alphora.guarded-migration-schema.v1", schema])).hexdigest()


def migration_status_bytes(plan, challenge, *, phase):
    if type(plan) is not GuardedMigrationPlan:
        raise ValueError("MIGRATION_PLAN")
    if type(phase) is not str or phase not in ("PENDING", "CONFIRMED"):
        raise ValueError("MIGRATION_RECOVERY_PHASE")
    return _canonical(["alphora.guarded-migration-status.v1",
                       _digest(challenge), phase, plan.fields(),
                       plan.revision + int(phase == "CONFIRMED")])


def inspect_guarded_migration_recovery(db, *, pinned_plan, predecessor_schema,
                                       successor_schema, transport, verify_proof):
    """Compare actual state, not a caller-supplied observed digest.

    All results are offline observations, not permission to confirm or admit
    either schema. Caller must roll back outer transaction on any error.
    """
    if type(pinned_plan) is not GuardedMigrationPlan or not callable(verify_proof):
        raise ValueError("MIGRATION_PIN_REQUIRED")
    pinned_plan.fields()
    if (migration_schema_digest(predecessor_schema)
            != pinned_plan.predecessor_schema_digest
            or migration_schema_digest(successor_schema)
            != pinned_plan.successor_schema_digest):
        raise ValueError("MIGRATION_RECOVERY_SCHEMA_PIN")
    challenge = token_hex(32)
    phase, proof = transport.read_migration_status(pinned_plan, challenge)
    message = migration_status_bytes(pinned_plan, challenge, phase=phase)
    if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
            or verify_proof(pinned_plan.identity.gate_identity_digest,
                            message, proof) is not True):
        raise ValueError("MIGRATION_RECOVERY_UNAUTHENTICATED")
    schema = tuple(db.execute(
        "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
        "ORDER BY type COLLATE BINARY,name COLLATE BINARY"))
    if schema == predecessor_schema:
        actual = equity_witness_checkpoint_digest(
            db, expected_schema=predecessor_schema)
        if actual != pinned_plan.predecessor_digest:
            raise ValueError("MIGRATION_RECOVERY_STATE_MISMATCH")
        if phase != "PENDING":
            raise ValueError("MIGRATION_RECOVERY_CONFIRMED_PREDECESSOR")
        return "PENDING_PREDECESSOR"
    if schema == successor_schema:
        actual = guarded_equity_witness_checkpoint_digest(
            db, expected_schema=successor_schema)
        if actual != pinned_plan.successor_digest:
            raise ValueError("MIGRATION_RECOVERY_STATE_MISMATCH")
        return phase + "_SUCCESSOR"
    raise ValueError("MIGRATION_RECOVERY_SCHEMA_MISMATCH")


def inspect_committed_guarded_migration_recovery(path, *, pinned_plan,
                                                 predecessor_schema,
                                                 successor_schema,
                                                 transport, verify_proof):
    """Offline fresh-connection observation under a SQLite writer reservation.

    A trusted offline caller must supply the independently identified file.
    Never open a new database or accept a caller's transaction/snapshot. A
    competing writer causes immediate failure, including a staged migration.
    This is committed-view evidence only: it does not prove fsync, file
    identity, independent authority durability or ownership after return.
    Never use this result to confirm migration or admit runtime activity.
    """
    uri = Path(path).resolve(strict=True).as_uri() + "?mode=rw"
    db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=0)
    try:
        for pragma in ("foreign_keys=ON", "trusted_schema=OFF",
                       "recursive_triggers=ON"):
            db.execute("PRAGMA " + pragma)
        db.execute("BEGIN IMMEDIATE")
        return inspect_guarded_migration_recovery(
            db, pinned_plan=pinned_plan, predecessor_schema=predecessor_schema,
            successor_schema=successor_schema, transport=transport,
            verify_proof=verify_proof)
    finally:
        try:
            if db.in_transaction:
                db.rollback()
        finally:
            db.close()
