"""Restricted V3 committed-operation reconciliation; never execution authority.

All pins (including the catalog, request digest and successor commitment)
must be obtained from independently trusted evidence before calling. This
component does not implement authentication, external rollback resistance,
genesis, failed-attempt release or historical replay after a later revision.
Only cooperating writers using the same financial and registry locks are
covered. No operational OMS caller is enabled here.
"""
from contextlib import closing
from pathlib import Path

from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_registry import (
    _digest, _read, _store, _require_enrollment, _legacy_operation,
)
from ._financial_operation_receipt import _receipt_row, _receipt_history_locked
from ._financial_preflight import _financial_state_commitment_locked
from ._independent_veto_prepare import _identity, _open

_ERROR = "FINANCIAL_OPERATION_FINALIZATION_UNVERIFIED"


def _finalize_committed_operation(registry, *, store, expected_catalog,
                                  expected, required_loss=None, expected_enrollment=None,
                                  **operation_identity):
    """Advance only a consumed, durably committed exact successor.

    Own a fresh financial write lock (no financial DML), then the registry
    lock. Repeat of the immediately finalized operation is read-only. LOSS
    is sticky even when published after financial COMMIT. On uncertainty
    the caller must quarantine; never infer permission to retry a mutation.
    If an independently trusted witness already records LOSS, required_loss
    pins that exact token before any registry DML and during cold readback.
    None means no external LOSS assertion, NOT proof of CLEAR. This helper
    cannot authenticate, fetch or protect the witness itself. A supplied
    enrollment pin must be the original independently authenticated immutable
    registry fields, not a new pin derived from the finalization candidate.
    """
    from ._receipt_persistence_v2 import _reject_unsupported_receipt_catalog
    if expected_catalog is not None:
        _reject_unsupported_receipt_catalog(expected_catalog)
    receipt = _receipt_row(**operation_identity)
    successor, portfolio, authority, epoch, operation, prior, _ = receipt
    _legacy_operation(operation)
    expected = _digest(expected)
    if required_loss is not None:
        required_loss = _identity(required_loss)
    if expected_catalog is None or expected == prior or store is None:
        raise ValueError(_ERROR)
    identity = (portfolio, authority, epoch)
    registry, store = Path(registry).absolute(), Path(store).absolute()
    if (registry.resolve(strict=True) != registry
            or store.resolve(strict=True) != store or store.samefile(registry)):
        raise ValueError(_ERROR)
    pending = (successor - 1, prior, operation, expected, 1)
    finalized = (successor, expected, None, None, 0)

    # Obtain the identity from the assumed independently trusted registry,
    # not from stat() on the caller-selected financial file. Do not hold
    # this preliminary registry lock while acquiring the financial lock.
    # The subsequent financial -> registry lock order remains unchanged.
    with closing(_open(registry)) as enrollment:
        enrollment.execute("BEGIN IMMEDIATE")
        pin = _read(enrollment, identity)
        _require_enrollment(pin, expected_enrollment)
        _store(registry, pin, store)
        if required_loss is not None and pin[5] != required_loss:
            raise ValueError(_ERROR)
    with _open_enrolled_financial_connection(
            str(store), device=pin[7], inode=pin[8]) as financial:
        financial.execute("BEGIN IMMEDIATE")
        # Compute strict main-only evidence before integrity_check, which
        # can introduce a temp namespace even without application DML.
        if (_financial_state_commitment_locked(financial, expected_catalog) != expected):
            raise ValueError(_ERROR)
        history = _receipt_history_locked(financial, expected_catalog)
        if len(history) != successor or history[-1] != receipt:
            raise ValueError(_ERROR)
        if (financial.execute("PRAGMA main.foreign_key_check").fetchall()
                or financial.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
            raise ValueError(_ERROR)
        with closing(_open(registry)) as db:
            db.execute("BEGIN IMMEDIATE")
            old = _read(db, identity)
            _store(registry, old, store)
            if old[:5] != pin[:5] or old[6:9] != pin[6:9]:
                raise ValueError(_ERROR)
            if required_loss is not None and old[5] != required_loss:
                raise ValueError(_ERROR)
            if old[9:] == pending:
                new = old[:9] + finalized
                before = db.total_changes
                cursor = db.execute(
                    "UPDATE main.veto_registry_v3 SET revision=?, commitment=?, "
                    "operation=NULL, expected=NULL, commit_started=0 WHERE id=1 "
                    "AND revision=? AND commitment=? AND operation=? "
                    "AND expected=? AND commit_started=1",
                    (successor, expected, *pending[:4]))
                if (cursor.rowcount != 1 or db.total_changes - before != 1
                        or _read(db, identity) != new):
                    raise ValueError(_ERROR)
                _store(registry, new, store)
                db.commit()
            elif old[9:] == finalized:
                new = old
                # Exact current-revision replay performs no registry DML.
            else:
                raise ValueError(_ERROR)
        # Still hold the financial lock during a fresh durable registry
        # observation. A cooperating LOSS may have appeared in the gap.
        with closing(_open(registry)) as db:
            db.execute("BEGIN IMMEDIATE")
            observed = _read(db, identity)
            _store(registry, observed, store)
            if (observed[:5] != new[:5] or observed[6:] != new[6:]
                    or (new[5] is not None and observed[5] != new[5])
                    or (required_loss is not None and observed[5] != required_loss)):
                raise ValueError(_ERROR)
        return observed
