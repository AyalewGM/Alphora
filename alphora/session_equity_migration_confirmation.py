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
        transport, verify_proof, verify_file_enrollment, expected_phase,
        consume_confirmation_attempt, hold_consumed_attempt):
    """One explicit offline attempt, holding the same writer reservation.

    Transport must CAS the exact independent PENDING plan to CONFIRMED.
    The caller must supply an independently retained phase, not one inferred
    from the transport or financial store. PENDING permits one explicit CAS
    attempt, only after independently durable one-way attempt consumption;
    CONFIRMED is recovery-only and can never issue a CAS or consume a claim.
    Both paths require a context holding the exact consumed attempt under
    a continuous writer reservation through authority verification. The
    trusted caller must bind both callbacks to the same authenticated,
    rollback-protected journal; this adapter cannot establish that binding.
    The context must check the exact consumed pin on entry and normal exit.
    A consumed attempt cannot be reset.
    After ambiguous failure, independently reconcile; never replay the CAS.
    A phase mismatch is a refusal, not a retry or a phase refresh. No return
    value grants runtime or migration admission.
    """
    return _guarded_migration_offline(
        path, pinned_plan=pinned_plan, predecessor_schema=predecessor_schema,
        successor_schema=successor_schema, transport=transport,
        verify_proof=verify_proof, verify_file_enrollment=verify_file_enrollment,
        expected_phase=expected_phase,
        consume_confirmation_attempt=consume_confirmation_attempt,
        hold_consumed_attempt=hold_consumed_attempt, observation_only=False)


def inspect_consumed_guarded_migration_offline(
        path, *, pinned_plan, predecessor_schema, successor_schema,
        transport, verify_proof, verify_file_enrollment, expected_phase,
        hold_consumed_attempt):
    """Read-only observation for an independently retained consumed attempt.

    Require the exact externally pinned phase, committed successor and held
    consumed journal. A PENDING result is stranded/blocked, not permission
    to retry, reset or confirm. CONFIRMED is evidence only, not admission.
    The trusted caller still owns operator authentication, independent
    storage and connection ownership, transport deadlines and audit.
    """
    return _guarded_migration_offline(
        path, pinned_plan=pinned_plan, predecessor_schema=predecessor_schema,
        successor_schema=successor_schema, transport=transport,
        verify_proof=verify_proof, verify_file_enrollment=verify_file_enrollment,
        expected_phase=expected_phase, consume_confirmation_attempt=None,
        hold_consumed_attempt=hold_consumed_attempt, observation_only=True)


def _guarded_migration_offline(
        path, *, pinned_plan, predecessor_schema, successor_schema,
        transport, verify_proof, verify_file_enrollment, expected_phase,
        consume_confirmation_attempt, hold_consumed_attempt, observation_only):
    if (type(pinned_plan) is not GuardedMigrationPlan
            or not callable(verify_proof)
            or not callable(verify_file_enrollment)
            or (not observation_only and not callable(consume_confirmation_attempt))
            or not callable(hold_consumed_attempt)):
        raise ValueError("MIGRATION_CONFIRMATION_PIN_REQUIRED")
    pinned_plan.fields()
    if type(expected_phase) is not str or expected_phase not in ("PENDING", "CONFIRMED"):
        raise ValueError("MIGRATION_CONFIRMATION_PHASE_PIN_REQUIRED")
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

        if observation_only:
            # No attempt consumption or CAS is reachable from this branch.
            # Hold both local writer reservations while checking the proof
            # and committed successor, then recheck enrollment before exit.
            with hold_consumed_attempt(pinned_plan) as held:
                if held is not True:
                    raise ValueError("MIGRATION_CONFIRMATION_CONSUMED_PIN_REQUIRED")
                enrolled()
                observed = observe()
                if observed != expected_phase + "_SUCCESSOR":
                    raise ValueError("MIGRATION_CONFIRMATION_PHASE_MISMATCH")
                enrolled()
                return observed

        if expected_phase == "CONFIRMED":
            # Check the expected authority state first so a false phase pin
            # cannot trigger any attempt-journal mutation. Re-observe while
            # holding both writer reservations before returning.
            if observe() != "CONFIRMED_SUCCESSOR":
                raise ValueError("MIGRATION_CONFIRMATION_PHASE_MISMATCH")
            with hold_consumed_attempt(pinned_plan) as held:
                if held is not True:
                    raise ValueError("MIGRATION_CONFIRMATION_CONSUMED_PIN_REQUIRED")
                enrolled()
                if observe() != "CONFIRMED_SUCCESSOR":
                    raise ValueError("MIGRATION_CONFIRMATION_PHASE_MISMATCH")
                enrolled()
                return "CONFIRMED_SUCCESSOR"
        phase = observe()
        if phase == "CONFIRMED_SUCCESSOR":
            raise ValueError("MIGRATION_CONFIRMATION_PHASE_MISMATCH")
        if phase != "PENDING_SUCCESSOR":
            raise ValueError("MIGRATION_CONFIRMATION_NOT_COMMITTED")
        enrolled()
        # Commit the independently retained attempt pin before any transport
        # write. Even a crash before the request conservatively consumes it.
        if consume_confirmation_attempt(pinned_plan) is not True:
            raise ValueError("MIGRATION_CONFIRMATION_ATTEMPT_NOT_CONSUMED")
        with hold_consumed_attempt(pinned_plan) as held:
            if held is not True:
                raise ValueError("MIGRATION_CONFIRMATION_CONSUMED_PIN_REQUIRED")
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
