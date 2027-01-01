"""Atomically persist a session-pinned offline loss halt in the paper book.

This deliberately uses existing OfflineReservations SQLite transaction and
persisted halt key rather than creating a second, inconsistent risk store.
No polling, connectivity, fabricated fills, broker actions or auth semantics.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal as D

from .offline_portfolio_mark import (
    HeldPosition, MarkResult, PortfolioMarkInput, SourceQuote,
    mark_reconciled_paper_portfolio, observe_exact_reconciled_paper_portfolio,
)
from .reservations import OfflineReservations, PaperBookSnapshot
from .risk import INITIAL_EQUITY


@dataclass(frozen=True)
class ObservedPortfolioMark:
    valid: bool
    reason: str
    mark: MarkResult | None = None
    book: PaperBookSnapshot | None = None


def observe_offline_portfolio_mark(
    book: OfflineReservations,
    quotes: tuple[SourceQuote, ...],
    *,
    as_of: datetime,
    reconciled: bool = False,
    session_verified: bool = False,
    mode: str = "paper",
) -> ObservedPortfolioMark:
    """Read the current book, calculate bid-side equity, and persist a loss stop.

    A single BEGIN IMMEDIATE transaction serializes snapshot extraction,
    valuation and the SQLite halt write. Invalid/unreconciled observations
    return NO book or usable account. An already halted book cannot unhalt.

    Important: caller claims of quote source and exchange session are NOT
    authenticated. This is a manually invoked offline risk observation, not
    a required guard on every subsequent ledger mutation, nor a trade API.
    """
    if mode != "paper":
        return ObservedPortfolioMark(False, "REAL_TRADING_DISABLED")
    if type(book) is not OfflineReservations or reconciled is not True:
        return ObservedPortfolioMark(False, "INVALID_OR_UNRECONCILED_BOOK")
    if session_verified is not True:
        return ObservedPortfolioMark(False, "UNVERIFIED_SESSION")

    # Existing reservations own the halt and all book accounting. Do NOT
    # hold only a read transaction: a synthetic fill could otherwise change
    # holdings after we mark them but before the loss halt commits.
    with book._write():
        snapshot = book._snapshot()
        if snapshot.pending:
            return ObservedPortfolioMark(False, "PENDING_ORDER_RECONCILIATION")
        # The valuation must use the same verified session-pinned policy as
        # admission and direct loss observation, including the exact fallback.
        # Do not expose an apparently valid mark under a drifted policy.
        policy = book._effective_policy_locked()
        # snapshot.halted includes the temporary CHECKING/FATAL guard.
        # Value using the durable halt flag instead: a safe quote during
        # CHECKING must not become a terminal loss halt, while a true breach
        # must still persist even if the public snapshot is already halted.
        persistent_halt = book._meta("halted") == "1"
        input_snapshot = PortfolioMarkInput(
            session_id=snapshot.session_id,
            session_open_equity=INITIAL_EQUITY,
            cash=snapshot.cash,
            positions=tuple(HeldPosition(sym, qty)
                            for sym, qty, _basis in snapshot.positions),
            reconciled=True,
            pending_state_clear=True,
            halted=persistent_halt,
        )
        mark = mark_reconciled_paper_portfolio(
            input_snapshot, quotes, as_of=as_of, mode=mode,
            session_verified=session_verified, policy=policy,
        )
        legacy_loss = False
        if not mark.valid or mark.account is None:
            if mark.reason != "UNREPRESENTABLE_VALUATION":
                return ObservedPortfolioMark(False, mark.reason)
            # Exact historical cash may contain a settled fractional-cent
            # receipt. It may prove a loss veto, but must never produce an
            # executable account or relax the existing cent-cash contract.
            exact = observe_exact_reconciled_paper_portfolio(
                input_snapshot, quotes, as_of=as_of, mode=mode,
                session_verified=session_verified, policy=policy,
            )
            if not exact.valid or exact.halt_required is not True:
                return ObservedPortfolioMark(False, mark.reason)
            if (exact.admission_blocked is not True
                    or exact.settled_cash != snapshot.cash
                    or exact.session_id != snapshot.session_id
                    or exact.opening_equity != input_snapshot.session_open_equity):
                return ObservedPortfolioMark(False, "ACCOUNT_RECONCILIATION_FAILED")
            legacy_loss = True
        elif (mark.account.cash != snapshot.cash
                or mark.account.session_id != snapshot.session_id):
            # Defense in depth against mismatched local accounting inputs.
            return ObservedPortfolioMark(False, "ACCOUNT_RECONCILIATION_FAILED")
        halt_required = legacy_loss or mark.halt_required
        if halt_required and not persistent_halt:
            book._persist_halt_in_transaction()
        confirmed = book._snapshot()
        if halt_required and book._meta("halted") != "1":
            # A CHECKING/FATAL guard cannot prove the terminal loss halt
            # survived; require the durable storage bit inside this txn.
            raise ValueError("PERSISTENT_HALT_VERIFICATION_FAILED")
        if legacy_loss:
            # The veto is durable, but the strict mark remains invalid.
            return ObservedPortfolioMark(False, "DAILY_LOSS_HALT_REQUIRED")
        return ObservedPortfolioMark(True, mark.reason, mark, confirmed)
