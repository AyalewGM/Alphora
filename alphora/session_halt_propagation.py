"""Offline safety-only bridge for a previously committed checkpoint halt (#42).

Not a mark source, dispatch authorization, general financial writer, or rollover.
The operational owner must still fence every writer and honor either durable halt.
"""
from dataclasses import replace

from .reservations import OfflineReservations
from .session_equity_history import equity_epoch_snapshot


def propagate_committed_checkpoint_halt(book, *, authority_id, account_digest,
                                        generation):
    """Copy a validated, already committed one-way veto into the same book.

    Own a separate safety-only commit so later rejected admission cannot undo
    it. Never join a speculative transaction or infer a loss from caller
    equity. Identity arguments bind local history, not external authenticity.
    A successful return is only a persisted veto, never permission to trade.
    """
    if type(book) is not OfflineReservations:
        raise ValueError("HALT_PROPAGATION_BOOK_REQUIRED")
    db = book._db
    if db.in_transaction:
        raise ValueError("HALT_PROPAGATION_SEPARATE_TRANSACTION_REQUIRED")
    if [row[1] for row in db.execute("PRAGMA database_list")] != ["main"]:
        raise ValueError("HALT_PROPAGATION_MAIN_ONLY")
    identity = dict(authority_id=authority_id, account_digest=account_digest,
                    generation=generation)
    # BEGIN IMMEDIATE, retaining existing FATAL-on-observed-corruption behavior.
    with book._validated_write(allow_terminal_halt=True) as before:
        current = equity_epoch_snapshot(db, **identity)
        state = current.state
        if (state.session_id != before.session_id
                or state.opening_equity != before.session_open_equity
                or state.policy.risk_policy() != book._policy):
            raise ValueError("HALT_PROPAGATION_SESSION_POLICY_MISMATCH")
        if not state.halted:
            raise ValueError("HALT_PROPAGATION_CHECKPOINT_NOT_HALTED")
        changes = db.total_changes
        already = book._meta("halted") == "1"
        if not already:
            book._persist_terminal_halt()
        if (db.total_changes - changes != (0 if already else 1)
                or book._meta("halted") != "1"
                or book._snapshot() != replace(before, halted=True)
                or equity_epoch_snapshot(db, **identity) != current):
            raise ValueError("HALT_PROPAGATION_WRITE_MISMATCH")
