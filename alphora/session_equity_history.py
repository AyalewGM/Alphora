"""Inert fingerprint of the session-equity checkpoint and halt history.

This covers the five existing checkpoint tables only, NOT the actual OMS,
cash/positions, venue, fees, pending orders or effective runtime policy.
The identity arguments must come from a future trusted enrollment adapter.
No signature, retention, admission, recovery, activation or runtime activation.
"""
from dataclasses import dataclass
import hashlib
import sqlite3

from .session_authority_contract import _canonical, valid_authority_generation
from .session_equity import (
    SessionEquityCheckpoint, SessionEquityState, _book_enrollment_present, _receipt,
)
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


def _equity_snapshot(db, *, authority_id, account_digest, generation):
    """Bind exact stored records, including historical halt and mark evidence.

    Read and validate under the checkpoint's existing transaction boundary.
    If called inside an outer transaction the digest describes its tentative
    state; it is never proof of a durable commit. Exact stored text is bound
    intentionally (even equivalent decimal spellings change the fingerprint).
    A book-backed checkpoint must also match its local enrollment witness.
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
            # Do not initialize TEMP just to check for shadowing. The
            # main-only financial owner requires unchanged topology.
            has_temp = any(row[1] == "temp" for row in db.execute("PRAGMA database_list"))
            if has_temp and db.execute(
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
            state = checkpoint._read()
            checkpoint._book_enrollment(state)
            records = []
            for table, order in _TABLES:
                cursor = db.execute(f"SELECT * FROM main.{table} ORDER BY {order}")
                rows = [list(row) for row in cursor.fetchall()]
                if any(type(value) not in (str, int, type(None))
                       for row in rows for value in row):
                    raise ValueError("EQUITY_HISTORY_RECORD")
                records.append([table, [col[0] for col in cursor.description], rows])
            history = hashlib.sha256(_canonical([
                "alphora.session-equity-history.v1", authority_id, account_digest,
                generation, [list(row) for row in schema], records,
            ])).hexdigest()
            # _read validates the complete linked rollover history, including
            # the active opening and all global revisions. The transition
            # revision stays stable across subsequent marks and halts.
            row = db.execute("SELECT revision,opening_source_receipt FROM main.session_equity_rollovers "
                             "WHERE next_session=?", (state.session_id,)).fetchone()
            opening_revision = 0 if row is None else row[0]
            epoch_payload = [
                "alphora.session-opening-epoch.v1", authority_id, account_digest,
                generation, state.session_id, opening_revision,
                state.opening_receipt, format(state.opening_equity, 'f'), state.policy_receipt,
            ]
            if row is not None and row[1] is not None:
                epoch_payload[0] = "alphora.session-opening-epoch.v2"
                epoch_payload.append(row[1])
            epoch = hashlib.sha256(_canonical(epoch_payload)).hexdigest()
            return EquityEpochSnapshot(epoch, opening_revision, state, history)
    except (sqlite3.Error, TypeError, ArithmeticError) as exc:
        raise ValueError("EQUITY_HISTORY_INVALID") from exc


@dataclass(frozen=True)
class EquityEpochSnapshot:
    """Local comparison evidence, never admission authority or a commit receipt."""
    epoch_digest: str
    opening_revision: int
    state: SessionEquityState
    history_digest: str


def equity_epoch_snapshot(db, *, authority_id, account_digest, generation):
    """Read stable opening identity and mutable risk state in one transaction.

    The epoch identifies the validated opening record, not the latest mark.
    Compare the complete current state/revision and guard inside the future
    common writer transaction; an epoch match alone never permits dispatch.
    The caller must pin enrollment independently. An outer transaction makes
    this view tentative; no runtime activation or restore protection is implied.
    """
    return _equity_snapshot(db, authority_id=authority_id,
                            account_digest=account_digest, generation=generation)


def equity_history_digest(db, *, authority_id, account_digest, generation):
    """Preserve the existing v1 full-history comparison contract."""
    return _equity_snapshot(db, authority_id=authority_id,
                            account_digest=account_digest,
                            generation=generation).history_digest


def revalidate_equity_epoch_in_transaction(
        db, expected, *, authority_id, account_digest, generation):
    """Compare a captured snapshot with current checkpoint evidence.

    Integration seam only: the future common financial owner MUST already
    hold its serialized writer capability, and separately check the guard,
    effective policy, marks and order-specific risk. sqlite3.in_transaction
    only rejects obvious misuse; a deferred read transaction also satisfies
    it and is NOT a writer capability. This function does not acquire,
    authorize or release that capability. Matching halted state is evidence,
    not permission to dispatch. Never use this to authenticate a restore.
    """
    if not isinstance(db, sqlite3.Connection) or not db.in_transaction:
        raise ValueError("EQUITY_EPOCH_OWNER_TRANSACTION_REQUIRED")
    if type(expected) is not EquityEpochSnapshot:
        raise ValueError("EQUITY_EPOCH_EXPECTED_SNAPSHOT_REQUIRED")
    current = equity_epoch_snapshot(db, authority_id=authority_id,
                                    account_digest=account_digest,
                                    generation=generation)
    if current != expected:
        raise ValueError("STALE_EQUITY_EPOCH_SNAPSHOT")
    return current


def reject_checkpoint_buy_veto(db, book_snapshot, policy, *, opening_equity=None):
    """Additional local veto for the existing serialized reservation writer.

    Never authorizes a BUY, proves enrollment, or substitutes for mandatory
    OMS dispatch ownership. The caller already owns BEGIN IMMEDIATE; a
    deferred reader is not sufficient. No checkpoint objects is the legacy
    compatibility case only if no local enrollment witness remains. A full 
    file restore or removal of both families still requires independent trust.
    An explicit opening_equity must be pinned by the owning book, never taken
    from a caller mark. Legacy snapshots without an opening field must supply
    it explicitly; rollover still requires independent enrollment evidence.
    """
    if not db.in_transaction:
        raise ValueError("CHECKPOINT_BUY_OWNER_REQUIRED")
    schema = db.execute(
        "SELECT type,name FROM main.sqlite_master "
        "WHERE lower(name) GLOB 'session_equity_*' "
        "OR lower(tbl_name) GLOB 'session_equity_*'").fetchall()
    witness_present = _book_enrollment_present(db)
    if not schema:
        if witness_present:
            raise ValueError("CHECKPOINT_BUY_ENROLLED_SCHEMA_MISSING")
        return
    if ([row[1] for row in db.execute("PRAGMA database_list")] != ["main"]
            or {name for kind, name in schema if kind == "table"}
            != {table for table, _ in _TABLES}
            or {name for kind, name in schema if kind == "trigger"} != _TRIGGERS
            or any(kind not in ("table", "trigger", "index")
                   for kind, _ in schema)):
        raise ValueError("CHECKPOINT_BUY_SCHEMA_INVALID")
    checkpoint = SessionEquityCheckpoint(db)
    state = checkpoint._read()
    checkpoint._book_enrollment(state)
    if opening_equity is None:
        opening_equity = getattr(book_snapshot, "session_open_equity", None)
    if (state.session_id != book_snapshot.session_id
            or state.opening_equity != opening_equity
            or state.policy.risk_policy() != policy):
        raise ValueError("CHECKPOINT_BUY_SESSION_POLICY_MISMATCH")
    if state.halted:
        raise ValueError("RISK_VETO:CHECKPOINT_BUY_HALTED")


def commit_session_loss_observation(
        db, expected, *, authority_id, account_digest, generation,
        equity, receipt, reconciled=False, marks_verified=False,
        require_new_receipt=False):
    """Commit local checkpoint evidence before speculative admission.

    Internal paper-only seam. A trusted owner must authenticate fresh marks,
    actual financial state, clock and enrollment; this is not admission or
    runtime authority. Never join an outer transaction. On ambiguous commit
    recover by reading the current epoch; an exception is not proof of commit.

    The admission preparation path must request require_new_receipt=True:
    a retained receipt is recovery evidence only, never a new observation.
    Reject prior-session mark receipts and any retained opening receipt too;
    a new epoch/revision cannot make historical evidence fresh.
    This does not authenticate a previously unseen receipt or its timestamp.
    The owner must still verify provenance and freshness, then revalidate
    the committed epoch and all financial inputs before any admission.
    """
    if type(require_new_receipt) is not bool:
        raise ValueError("LOSS_OBSERVATION_RECEIPT_MODE_INVALID")
    if (not isinstance(db, sqlite3.Connection) or db.in_transaction
            or getattr(db, "autocommit", None) is False):
        raise ValueError("LOSS_OBSERVATION_SEPARATE_TRANSACTION_REQUIRED")
    identity = dict(authority_id=authority_id, account_digest=account_digest,
                    generation=generation)
    checkpoint = SessionEquityCheckpoint(db)
    with checkpoint._atomic():
        databases = db.execute("PRAGMA database_list").fetchall()
        if (len(databases) != 1 or databases[0][1] != "main"
                or not databases[0][2]
                or db.execute("PRAGMA main.journal_mode").fetchone()
                not in (("delete",), ("truncate",), ("persist",), ("wal",))
                or db.execute("PRAGMA main.synchronous").fetchone() not in ((2,), (3,))):
            raise ValueError("LOSS_OBSERVATION_UNSAFE_DURABILITY")
        current = revalidate_equity_epoch_in_transaction(db, expected, **identity)
        if require_new_receipt:
            _receipt(receipt)
            # The checkpoint's ordinary replay key is session-local. A new
            # admission observation must not reuse any retained boundary or
            # prior-session mark, even with the current revision.
            retained = db.execute(
                "SELECT 1 FROM main.session_equity_marks "
                "WHERE receipt=? AND session_id<>? "
                "UNION ALL SELECT 1 FROM main.session_equity_genesis "
                "WHERE opening_receipt=? "
                "UNION ALL SELECT 1 FROM main.session_equity_rollovers "
                "WHERE opening_receipt=? OR opening_source_receipt=? LIMIT 1",
                (receipt, current.state.session_id, receipt, receipt, receipt)).fetchone()
            if retained is not None:
                raise ValueError("LOSS_OBSERVATION_NEW_RECEIPT_REQUIRED")
        enrolled = _book_enrollment_present(db)
        changes = db.total_changes
        state = checkpoint.observe(
            session_id=current.state.session_id, equity=equity, receipt=receipt,
            expected_revision=current.state.revision, reconciled=reconciled,
            marks_verified=marks_verified)
        if require_new_receipt and state == current.state:
            raise ValueError("LOSS_OBSERVATION_NEW_RECEIPT_REQUIRED")
        # A retained replay does no DML; otherwise mark, checkpoint, optional
        # first halt event and optional enrollment witness must be written.
        count = 0 if state == current.state else (
            2 + int(state.halted and not current.state.halted) + int(enrolled))
        result = equity_epoch_snapshot(db, **identity)
        if (result.state != state or result.epoch_digest != current.epoch_digest
                or db.total_changes - changes != count):
            raise ValueError("LOSS_OBSERVATION_WRITE_MISMATCH")
    if db.in_transaction:
        raise ValueError("LOSS_OBSERVATION_UNCOMMITTED")
    return result
