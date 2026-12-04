"""Internal #42 comparison seam, not authorization or runtime rollover.

Book and marked account views must be captured by the same checked financial
owner, with independently authenticated fresh marks and effective policy.
"""
from decimal import Decimal, DecimalException, Inexact, localcontext
from .reservations import PaperBookSnapshot
from .risk import PaperAccount, RiskPolicy
from .session_equity import _amount, _receipt
from .session_equity_history import revalidate_equity_epoch_in_transaction


def revalidate_session_risk_binding(
        db, expected, *, authority_id, account_digest, generation,
        book, account, effective_policy, expected_policy_receipt,
        expected_mark_receipt):
    """Compare exact current checkpoint, book and marked risk account.

    Does not acquire writer ownership, authenticate evidence, prove mark
    freshness, validate the reconciliation guard or authorize an order.
    The owner must poison/rollback a mismatched transaction and preserve
    durable quarantine. A matching halted state never permits a new BUY.
    """
    _receipt(expected_policy_receipt)
    _receipt(expected_mark_receipt)
    current = revalidate_equity_epoch_in_transaction(
        db, expected, authority_id=authority_id,
        account_digest=account_digest, generation=generation)
    state = current.state
    if (type(effective_policy) is not RiskPolicy
            or state.policy_receipt != expected_policy_receipt
            or state.policy.risk_policy() != effective_policy):
        raise ValueError("SESSION_RISK_POLICY_MISMATCH")
    if state.observations < 1 or state.last_mark_receipt != expected_mark_receipt:
        raise ValueError("SESSION_RISK_MARK_MISMATCH")
    if type(book) is not PaperBookSnapshot or type(account) is not PaperAccount:
        raise ValueError("SESSION_RISK_ACCOUNT_REQUIRED")
    if (book.session_id != state.session_id or account.session_id != state.session_id
            or _amount(book.session_open_equity, positive=True) != state.opening_equity
            or _amount(account.session_open_equity, positive=True) != state.opening_equity):
        raise ValueError("SESSION_RISK_OPENING_MISMATCH")
    if (type(book.halted) is not bool or type(account.halted) is not bool
            or book.halted != state.halted or account.halted != state.halted):
        raise ValueError("SESSION_RISK_HALT_MISMATCH")
    cash = _amount(book.cash)
    equity = _amount(account.equity, positive=True)
    if _amount(account.cash) != cash or cash > equity or equity != state.last_equity:
        raise ValueError("SESSION_RISK_ACCOUNT_MISMATCH")
    try:
        with localcontext() as ctx:
            ctx.prec = 80
            ctx.traps[Inexact] = True
            if (type(account.day_pnl) is not Decimal or not account.day_pnl.is_finite()
                    or account.day_pnl != equity - state.opening_equity):
                raise ValueError("SESSION_RISK_PNL_MISMATCH")
    except DecimalException as exc:
        raise ValueError("SESSION_RISK_PNL_MISMATCH") from exc
    return current
