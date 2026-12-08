"""Safety-only bridge to the existing single-session reservation book (#42).

This does not authorize a BUY, establish an authentic mark/authority, fence
legacy writers, or activate rollover. The caller must ensure mandatory
checkpoint vetoes on every admission path even before propagation completes.
"""
from dataclasses import replace
from decimal import Decimal

from .reservations import OfflineReservations
from .risk import INITIAL_EQUITY
from .session_equity_history import equity_epoch_snapshot, reject_checkpoint_buy_veto


def propagate_committed_checkpoint_halt(book, *, authority_id, account_digest,
                                        generation):
    """Commit a previously durable checkpoint veto to the same SQLite book.

    Never join a speculative transaction. The present book has only a fixed
    genesis opening balance; reject a mismatch instead of simulating rollover.
    Preserve cash, positions, pending reservations and reconciliation guard.
    Identity parameters are local comparison inputs, not authentication.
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
    with book._write():
        before = book._snapshot()
        guard = book._guard_state()
        current = equity_epoch_snapshot(db, **identity)
        state = current.state
        if (state.session_id != before.session_id
                or state.opening_equity != Decimal(book._meta("starting_cash"))
                or state.policy.risk_policy() != book._policy
                or book._meta("risk_policy") != book._policy.fingerprint()):
            raise ValueError("HALT_PROPAGATION_SESSION_POLICY_MISMATCH")
        if not state.halted:
            raise ValueError("HALT_PROPAGATION_CHECKPOINT_NOT_HALTED")
        changes = db.total_changes
        already = book._meta("halted") == "1"
        if not already:
            db.execute("UPDATE main.book_meta SET value='1' "
                       "WHERE key='halted' AND value='0'")
        if (db.total_changes - changes != (0 if already else 1)
                or book._meta("halted") != "1"
                or book._guard_state() != guard
                or book._snapshot() != replace(before, halted=True)
                or equity_epoch_snapshot(db, **identity) != current):
            raise ValueError("HALT_PROPAGATION_WRITE_MISMATCH")


def reject_current_book_checkpoint_buy_veto(book):
    """Read the checkpoint veto inside the *existing* serialized book owner.

    No writes, no separate transaction and no authority to admit or dispatch.
    The caller MUST already hold the book's BEGIN IMMEDIATE capability and
    invoke this before both new and retry BUYs and final dispatch. Merely
    having a transaction is not proof of that capability. The current book
    is intentionally single-session; never derive its opening from a mark.
    """
    if type(book) is not OfflineReservations or not book._db.in_transaction:
        raise ValueError("CHECKPOINT_BUY_OWNER_REQUIRED")
    db = book._db
    if [row[1] for row in db.execute("PRAGMA database_list")] != ["main"]:
        raise ValueError("CHECKPOINT_BUY_SCHEMA_INVALID")
    opening = Decimal(book._meta("starting_cash"))
    if (opening != INITIAL_EQUITY
            or book._meta("risk_policy") != book._policy.fingerprint()):
        raise ValueError("CHECKPOINT_BUY_SESSION_POLICY_MISMATCH")
    reject_checkpoint_buy_veto(db, book._snapshot(), book._policy,
                               opening_equity=opening)
