"""Restricted V3 committed-operation reconciliation; never execution authority.

All pins (including the catalog, request digest and successor commitment)
must be obtained from independently trusted evidence before calling. This
component does not implement authentication, external rollback resistance,
genesis or failed-attempt release. Historical terminal confirmation requires
an explicitly provisioned terminal-enabled registry and independently
authenticated original and current pins.
Only cooperating writers using the same financial and registry locks are
covered. No operational OMS caller is enabled here.
"""
from contextlib import closing, nullcontext
from pathlib import Path

from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_registry import (
    _digest, _read, _store, _require_enrollment, _legacy_operation,
    _v2_pending_token, _pinned_authority_clear, _terminal_enabled,
    _terminal_record,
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
    return _finalize_verified_successor(
        registry, store=store, expected_catalog=expected_catalog,
        expected=expected, required_loss=required_loss,
        expected_enrollment=expected_enrollment, receipt=receipt,
        successor=successor, identity=(portfolio, authority, epoch),
        prior=prior, operation=operation)


def _finalize_committed_v2_observation(
        registry, *, original_row, expected_catalog, candidate, expected,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        require_terminal):
    """Restricted reconciliation of an already consumed, committed observation.

    Every original pin must come from independently authenticated evidence.
    This function does not authenticate or authorize a commit, replay a write,
    check a live deadline after reboot, or permit admission. A historical
    deadline is bound to the original token, not used as fresh authorization.
    Independent LOSS (including unpublished registry LOSS) leaves PENDING
    quarantined. A caller requiring terminal retention must explicitly pin
    require_terminal=True; a missing or unexpected table rejects rather
    than silently downgrading. Use the separate read-only confirmation
    function, not a repeated finalization. False retains restricted old
    fixtures only, not recoverable terminal behavior.
    """
    if type(require_terminal) is not bool:
        raise ValueError(_ERROR)
    prior, expected, operation = _v2_finalization_identity(
        original_row, expected_catalog, candidate, expected,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        require_terminal=require_terminal)
    return _finalize_verified_successor(
        registry, store=original_row[6], expected_catalog=expected_catalog,
        expected=expected, required_loss=None,
        expected_enrollment=original_row[:5] + original_row[6:9],
        receipt=candidate, successor=candidate.successor,
        identity=candidate.scope[:3], prior=prior, operation=operation,
        typed_checkpoint=(expected_checkpoint_revision, expected_policy_receipt),
        require_terminal=require_terminal)


def _v2_finalization_identity(original_row, expected_catalog, candidate, expected,
                              checkpoint_revision, policy_receipt, deadline_ns, *, require_terminal):
    from ._receipt_persistence_v2 import _require_v2_catalog, _values
    _values(candidate)
    _require_v2_catalog(expected_catalog)
    if (type(original_row) is not tuple or len(original_row) != 14
            or type(original_row[0]) is not int or original_row[0] != 1
            or original_row[5] is not None
            or original_row[11:] != (None, None, 0)
            or candidate.scope[:3] != (original_row[1], original_row[2], original_row[4])
            or candidate.successor != original_row[9] + 1):
        raise ValueError(_ERROR)
    prior = _digest(original_row[10])
    expected = _digest(expected)
    if expected == prior:
        raise ValueError(_ERROR)
    operation = _v2_pending_token(
        original_row, expected_catalog, candidate,
        checkpoint_revision, policy_receipt, deadline_ns, require_terminal=require_terminal)
    return prior, expected, operation


def _record_terminal(db, terminal):
    cursor = db.execute(
        "INSERT INTO main.veto_registry_v3_terminal "
        "(revision,operation,predecessor,commitment) VALUES (?,?,?,?)", terminal)
    if cursor.rowcount != 1 or _terminal_record(db, terminal[0]) != terminal:
        raise ValueError(_ERROR)


def _confirm_v2_terminal_observation(
        registry, *, original_row, current_row, expected_catalog, candidate,
        expected, expected_checkpoint_revision, expected_policy_receipt, deadline_ns):
    """Historical outcome evidence only, never a fresh admission or write.

    The caller must independently authenticate BOTH pins and the candidate.
    Verify the original terminal token and receipt against a pinned current,
    finalized financial revision (possibly later than the requested one).
    No DML, no clearing of LOSS, no retry, no implied current authority.
    Pending or ambiguous current state remains quarantined.
    """
    from ._receipt_persistence_v2 import _v2_history_locked
    prior, expected, operation = _v2_finalization_identity(
        original_row, expected_catalog, candidate, expected,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        require_terminal=True)
    enrollment = original_row[:5] + original_row[6:9]
    if (type(current_row) is not tuple or len(current_row) != 14
            or current_row[11:] != (None, None, 0)
            or type(current_row[9]) is not int or current_row[9] < candidate.successor):
        raise ValueError(_ERROR)
    _require_enrollment(current_row, enrollment)
    registry = Path(registry).absolute()
    store = Path(original_row[6]).absolute()
    if registry.resolve(strict=True) != registry:
        raise ValueError(_ERROR)
    terminal = (candidate.successor, operation, prior, expected)
    with _open_enrolled_financial_connection(
            str(store), device=original_row[7], inode=original_row[8]) as financial:
        financial.execute("BEGIN IMMEDIATE")
        if _financial_state_commitment_locked(financial, expected_catalog) != current_row[10]:
            raise ValueError(_ERROR)
        history = _v2_history_locked(financial, expected_catalog)
        if len(history) != current_row[9] or history[candidate.successor - 1] != candidate:
            raise ValueError(_ERROR)
        if (financial.execute("PRAGMA main.foreign_key_check").fetchall()
                or financial.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
            raise ValueError(_ERROR)
        with closing(_open(registry)) as db:
            db.execute("BEGIN IMMEDIATE")
            observed = _read(db, candidate.scope[:3], require_terminal=True)
            _store(registry, observed, store)
            if (observed != current_row
                    or _terminal_record(db, candidate.successor) != terminal
                    or db.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
                raise ValueError(_ERROR)
            return terminal


def _finalize_verified_successor(
        registry, *, store, expected_catalog, expected, required_loss,
        expected_enrollment, receipt, successor, identity, prior, operation,
        typed_checkpoint=None, require_terminal=False):
    """Shared registry transition; typed observations require independent CLEAR."""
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
        if _terminal_enabled(enrollment) != require_terminal:
            raise ValueError(_ERROR)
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
        if typed_checkpoint is None:
            history = _receipt_history_locked(financial, expected_catalog)
        else:
            from ._receipt_persistence_v2 import (
                _v2_history_locked, _v2_content_and_economics_locked,
            )
            from .session_equity import SessionEquityCheckpoint
            history = _v2_history_locked(financial, expected_catalog)
            state = SessionEquityCheckpoint(financial)._snapshot_in_transaction()
            revision, policy = typed_checkpoint
            if (state.revision != revision + 1
                    or state.session_id != receipt.scope[3]
                    or state.policy_receipt != policy
                    or state.halted or state.permanent_veto_reason is not None
                    or _v2_content_and_economics_locked(financial, expected_catalog)
                    != (receipt.expected, receipt.economic_expected)):
                raise ValueError(_ERROR)
        if len(history) != successor or history[-1] != receipt:
            raise ValueError(_ERROR)
        if (financial.execute("PRAGMA main.foreign_key_check").fetchall()
                or financial.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
            raise ValueError(_ERROR)
        # Typed finalization serializes independent LOSS through registry
        # COMMIT and cold readback. Legacy behavior remains unchanged.
        guard = (nullcontext() if typed_checkpoint is None else
                 _pinned_authority_clear(registry, expected_enrollment))
        with guard:
            with closing(_open(registry)) as db:
                db.execute("BEGIN IMMEDIATE")
                old = _read(db, identity)
                if _terminal_enabled(db) != require_terminal:
                    raise ValueError(_ERROR)
                _store(registry, old, store)
                if old[:5] != pin[:5] or old[6:9] != pin[6:9]:
                    raise ValueError(_ERROR)
                if required_loss is not None and old[5] != required_loss:
                    raise ValueError(_ERROR)
                if typed_checkpoint is not None and old[5] is not None:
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
                    if require_terminal:
                        if typed_checkpoint is None:
                            raise ValueError(_ERROR)
                        _record_terminal(db, (successor, operation, prior, expected))
                    if (cursor.rowcount != 1
                            or db.total_changes - before != (2 if require_terminal else 1)
                            or _read(db, identity) != new):
                        raise ValueError(_ERROR)
                    _store(registry, new, store)
                    db.commit()
                elif typed_checkpoint is None and old[9:] == finalized:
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
                if (_terminal_enabled(db) != require_terminal
                        or (require_terminal and _terminal_record(db, successor)
                            != (successor, operation, prior, expected))):
                    raise ValueError(_ERROR)
                if (observed[:5] != new[:5] or observed[6:] != new[6:]
                        or (typed_checkpoint is not None and observed[5] is not None)
                        or (new[5] is not None and observed[5] != new[5])
                        or (required_loss is not None and observed[5] != required_loss)):
                    raise ValueError(_ERROR)
            return observed
