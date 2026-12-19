"""Draft exact valuation domain for pure PAPER guards (#42/#65).

Computational bounds, not authorization or a durable schema. Callers must
separately establish session, policy, settlement and evidence provenance.
"""
from decimal import Decimal, DecimalException
import re

SCALE = 62
UNIT = 10 ** SCALE
CASH_CAP = 10 ** 78 * UNIT
QUOTE_CAP = 10 ** 64 * UNIT
MAX_POSITIONS = 500
MAX_SHARES = 1_000_000_000
AGGREGATE_CAP = CASH_CAP + MAX_POSITIONS * MAX_SHARES * QUOTE_CAP
_CENT = UNIT // 100
_WIRE = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z", re.ASCII)


def scaled(value, *, signed=False, positive=False, cap=AGGREGATE_CAP,
           digits=142, exponent=142):
    """Exact scale-62 integer; reject before power allocation, never round."""
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError("INVALID_EXACT_VALUE")
    t = value.as_tuple()
    if len(t.digits) > digits or not -exponent <= t.exponent <= exponent:
        raise ValueError("INVALID_EXACT_VALUE")
    if value.is_zero():
        if positive:
            raise ValueError("INVALID_EXACT_VALUE")
        return 0
    if t.sign and not signed:
        raise ValueError("INVALID_EXACT_VALUE")
    coeff = 0
    for digit in t.digits:
        coeff = coeff * 10 + digit
    e = t.exponent
    while coeff % 10 == 0:
        coeff //= 10
        e += 1
    if e < -SCALE or len(str(coeff)) + e + SCALE > len(str(cap)):
        raise ValueError("INVALID_EXACT_VALUE")
    result = coeff * 10 ** (e + SCALE)
    if result >= cap:
        raise ValueError("INVALID_EXACT_VALUE")
    return -result if t.sign else result


def _plain(value):
    if type(value) is not int or abs(value) >= AGGREGATE_CAP:
        raise ValueError("INVALID_EXACT_VALUE")
    whole, fraction = divmod(abs(value), UNIT)
    suffix = "." + f"{fraction:062d}".rstrip("0") if fraction else ""
    return ("-" if value < 0 else "") + str(whole) + suffix


def as_decimal(value):
    """Construct without ambient Decimal operations, including signed P&L."""
    return Decimal(_plain(value))


def encode_valuation(value):
    """Canonical v2 wire value; version/provenance must be external."""
    if type(value) is not int or value < 0:
        raise ValueError("INVALID_EXACT_VALUE")
    return _plain(value)


def decode_valuation(text, *, positive=False):
    if (type(text) is not str or len(text) > 142
            or not _WIRE.fullmatch(text)):
        raise ValueError("INVALID_EXACT_VALUE")
    result = scaled(Decimal(text), positive=positive)
    if encode_valuation(result) != text:
        raise ValueError("INVALID_EXACT_VALUE")
    return result


def cash_scaled(value):
    result = scaled(value, cap=CASH_CAP)
    if result % _CENT:
        raise ValueError("INVALID_EXACT_VALUE")
    return result


def quote_scaled(value):
    result = scaled(value, positive=True, cap=QUOTE_CAP, digits=64, exponent=64)
    if len(encode_valuation(result)) > 64:
        raise ValueError("INVALID_EXACT_VALUE")
    return result


def policy_scaled(value):
    result = scaled(value, positive=True, cap=UNIT, digits=64, exponent=64)
    if len(encode_valuation(result)) > 64:
        raise ValueError("INVALID_EXACT_VALUE")
    return result


def loss_required(opening, current, fraction, *, prior_halt=False):
    """Inclusive loss test on authoritative scaled values; no rounding."""
    if (type(prior_halt) is not bool
            or any(type(v) is not int for v in (opening, current, fraction))
            or not 0 < opening < AGGREGATE_CAP
            or not 0 <= current < AGGREGATE_CAP
            or not 0 < fraction <= UNIT // 50):
        raise ValueError("INVALID_EXACT_VALUE")
    return prior_halt or (opening - current) * UNIT >= opening * fraction


def decode_legacy_cent(text, *, positive=False):
    """Numerical reader only; caller must pin v1 and preserve original bytes.

    Not evidence of successful historical validation, migration or authority.
    """
    if type(text) is not str or not text.isascii() or len(text) > 64:
        raise ValueError("INVALID_EXACT_VALUE")
    try:
        value = Decimal(text)
    except DecimalException as exc:
        raise ValueError("INVALID_EXACT_VALUE") from exc
    if not value.is_finite():
        raise ValueError("INVALID_EXACT_VALUE")
    if value.is_zero():
        if positive:
            raise ValueError("INVALID_EXACT_VALUE")
        return 0
    return cash_scaled(value) if not positive else _positive_cash(value)


def _positive_cash(value):
    result = cash_scaled(value)
    if result == 0:
        raise ValueError("INVALID_EXACT_VALUE")
    return result
