"""Offline serialized confirmation adapter; not runtime admission (#42).

Only a trusted composition root may supply the transport, proof verifier and
file enrollment verifier. The latter must independently authenticate the file
identity and keep the file namespace stable throughout this call. A path is
not an authenticated SQLite file descriptor. This adapter does not implement
that authority, durable CAS storage, filesystem durability or runtime wiring.
"""
from pathlib import Path
from secrets import token_hex
import sqlite3
import stat

from .session_equity_migration_proof import (
    GuardedMigrationPlan, migration_reply_bytes,
)
from .session_equity_migration_recovery import inspect_guarded_migration_recovery


def confirm_guarded_migration_offline(
        path, *, pinned_plan, predecessor_schema, successor_schema,
        transport, verify_proof, verify_file_enrollment):
    """One explicit offline attempt, holding the same writer reservation.

    Transport must CAS the exact independent PENDING plan to CONFIRMED.
    On ambiguous failure the caller must reconcile with the independent
    authority, not automatically retry. Already confirmed exact successor
    is read-only. No return value grants runtime or migration admission.
    """
    if (type(pinned_plan) is not GuardedMigrationPlan
            or not callable(verify_proof)
            or not callable(verify_file_enrollment)):
        raise ValueError("MIGRATION_CONFIRMATION_PIN_REQUIRED")
    pinned_plan.fields()
    resolved = Path(path).resolve(strict=True)

    def file_identity():
        # Local negative control, not authenticated enrollment or a stable
        # SQLite file descriptor. The independent namespace contract remains.
        try:
            info = resolved.stat(follow_symlinks=False)
        except OSError as exc:
            raise ValueError("MIGRATION_CONFIRMATION_FILE_IDENTITY") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("MIGRATION_CONFIRMATION_FILE_IDENTITY")
        return info.st_dev, info.st_ino

    initial_identity = file_identity()

    def enrolled():
        if (file_identity() != initial_identity
                or verify_file_enrollment(pinned_plan.identity, resolved) is not True
                or file_identity() != initial_identity):
            raise ValueError("MIGRATION_CONFIRMATION_FILE_IDENTITY")

    enrolled()
    db = sqlite3.connect(resolved.as_uri() + "?mode=rw", uri=True,
                         isolation_level=None, timeout=0)
    try:
        for pragma in ("foreign_keys=ON", "trusted_schema=OFF",
                       "recursive_triggers=ON"):
            db.execute("PRAGMA " + pragma)
        db.execute("BEGIN IMMEDIATE")
        enrolled()

        def observe():
            return inspect_guarded_migration_recovery(
                db, pinned_plan=pinned_plan,
                predecessor_schema=predecessor_schema,
                successor_schema=successor_schema, transport=transport,
                verify_proof=verify_proof)

        phase = observe()
        if phase == "CONFIRMED_SUCCESSOR":
            enrolled()
            return phase
        if phase != "PENDING_SUCCESSOR":
            raise ValueError("MIGRATION_CONFIRMATION_NOT_COMMITTED")
        enrolled()
        challenge = token_hex(32)
        proof = transport.confirm_migration(pinned_plan, challenge)
        message = migration_reply_bytes(pinned_plan, challenge, phase="CONFIRMED")
        if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
                or verify_proof(pinned_plan.identity.gate_identity_digest,
                                message, proof) is not True):
            raise ValueError("MIGRATION_CONFIRMATION_UNAUTHENTICATED")
        # A successful authority CAS may already be durable. Never issue a
        # fresh status request on a financial handle whose pathname identity
        # has visibly changed. Reject and require explicit reconciliation.
        if file_identity() != initial_identity:
            raise ValueError("MIGRATION_CONFIRMATION_FILE_IDENTITY")
        # Do not accept an acknowledged transition without a fresh independent
        # status observation and the same locked financial digest.
        if observe() != "CONFIRMED_SUCCESSOR":
            raise ValueError("MIGRATION_CONFIRMATION_UNRESOLVED")
        enrolled()
        return "CONFIRMED_SUCCESSOR"
    finally:
        try:
            if db.in_transaction:
                db.rollback()
        finally:
            db.close()
