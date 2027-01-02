"""Cash-only V3 historical BUY evidence contract; no writer or authority.

The future registry owner must reconstruct the exact predecessor from
authenticated ledger/checkpoint history under its lock, and obtain the
expected evidence digest independently of the candidate. A caller-computed
digest, terminal accounting balance or this check alone cannot authorize
admission or rollover. Held positions and partial pending fills are excluded
until their decision-time marks and remaining obligations are authenticated.
"""
from dataclasses import astuple, dataclass
from hashlib import sha256
from hmac import compare_digest
import json

from ._exact_valuation import UNIT, MAX_SHARES, cash_scaled, scaled, policy_scaled, loss_required
from ._receipt_transition_v2 import _ReceiptV2, _validate, _identifier, _digest
from .risk import DEFAULT_RISK_POLICY, _SYMBOL

_ERROR = "HISTORICAL_BUY_ADMISSION_UNVERIFIED"
_MAX_PENDING = 10000


@dataclass(frozen=True)
class _CashOnlyBuyEvidence:
    receipt: _ReceiptV2
    cash: object
    opening: object
    halted: bool
    symbol: str
    quantity: int
    limit: object
    stop: object
    fee: object
    # Entire cash-only predecessor, all symbols, full unsent holds only.
    # (order id, symbol, quantity, limit, fee); canonical order by id.
    pending: tuple


def _terms(symbol, quantity, limit, fee):
    if (type(symbol) is not str or not _SYMBOL.fullmatch(symbol)
            or type(quantity) is not int or not 0 < quantity <= MAX_SHARES):
        raise ValueError(_ERROR)
    price, fees = cash_scaled(limit), cash_scaled(fee)
    if not price:
        raise ValueError(_ERROR)
    return symbol, quantity, price, fees


def _cash_only_buy_digest(evidence):
    """Commit original terms and predecessor; not authentication."""
    if type(evidence) is not _CashOnlyBuyEvidence:
        raise ValueError(_ERROR)
    row = evidence.receipt
    _validate(row)
    if row.kind != "admit-buy" or type(evidence.halted) is not bool:
        raise ValueError(_ERROR)
    cash = cash_scaled(evidence.cash)
    opening = scaled(evidence.opening, positive=True)
    symbol, qty, price, fee = _terms(evidence.symbol, evidence.quantity,
                                      evidence.limit, evidence.fee)
    stop = cash_scaled(evidence.stop)
    if not 0 < stop < price:
        raise ValueError(_ERROR)
    if type(evidence.pending) is not tuple or len(evidence.pending) > _MAX_PENDING:
        raise ValueError(_ERROR)
    pending, last = [], ""
    for item in evidence.pending:
        if type(item) is not tuple or len(item) != 5:
            raise ValueError(_ERROR)
        ident, *terms = item
        _identifier(ident)
        if ident <= last or ident == row.order:
            raise ValueError(_ERROR)
        last = ident
        pending.append((ident, *_terms(*terms)))
    policy = DEFAULT_RISK_POLICY
    payload = ("alphora-cash-only-buy-evidence-v1", astuple(row),
               policy.fingerprint(), cash, opening, evidence.halted,
               symbol, qty, price, stop, fee, tuple(pending))
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"),
                         allow_nan=False).encode("ascii")
    return sha256(encoded).hexdigest()


def _require_cash_only_buy_evidence(evidence, *, expected_digest):
    """Reject unsafe original terms even if a digest matches.

    Default policy only. Cash is equity because the owner must separately
    establish zero positions. No external marks, partial holds, policy
    activation, SELL authorization or persisted halt transitions here.
    """
    _digest(expected_digest)
    if not compare_digest(_cash_only_buy_digest(evidence), expected_digest):
        raise ValueError(_ERROR)
    cash = cash_scaled(evidence.cash)
    opening = scaled(evidence.opening, positive=True)
    symbol, qty, price, fee = _terms(evidence.symbol, evidence.quantity,
                                      evidence.limit, evidence.fee)
    stop = cash_scaled(evidence.stop)
    reserved = exposure = 0
    for _, s, q, limit, budget in evidence.pending:
        _, q, p, f = _terms(s, q, limit, budget)
        hold = q * p + f
        reserved += hold
        if s == symbol:
            exposure += max(hold, q * price)
    policy = DEFAULT_RISK_POLICY
    new = qty * price + fee
    if (not cash or loss_required(opening, cash,
                                  policy_scaled(policy.daily_loss_fraction),
                                  prior_halt=evidence.halted)
            or reserved + new > cash
            or (exposure + new) * UNIT >
                cash * policy_scaled(policy.max_instrument_fraction)
            or ((price - stop) * qty + fee) * UNIT >
                cash * policy_scaled(policy.risk_per_trade_fraction)):
        raise ValueError(_ERROR)
    # No positive authorization result: successful return only establishes
    # bounded numerical consistency of the independently supplied evidence.
