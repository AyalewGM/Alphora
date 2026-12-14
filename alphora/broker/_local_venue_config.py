"""Immutable local paper venue genesis configuration, not risk authority.

The common owner must bind this before accepting any local venue evidence.
No implicit migration, defaults on reopen, adapter activation or session
rollover. Genesis cash is not current cash or session-opening equity.
"""
from dataclasses import dataclass
from decimal import Decimal, DecimalException, localcontext
from hashlib import sha256
import json

from .._exact_valuation import cash_scaled, scaled, encode_valuation, UNIT
from ._local_venue_events import _ident, _require_writer
from ._local_venue_lifecycle import LIFECYCLE_TABLES
from ._local_venue_quarantine import QUARANTINE_TABLES
from .paper import _venue_arithmetic_context

CONFIG_TABLES = ("local_venue_config_v1",)
_ALGORITHM = "offline-full-fill-cent-v1"


def _canonical_cash(value, *, positive=False):
    amount = cash_scaled(value)
    if positive and not amount:
        raise ValueError("INVALID_LOCAL_VENUE_CONFIG")
    # Match the current adapter's 50-digit cent quantization domain.
    text = encode_valuation(amount)
    if len(text.split(".")[0]) > 48:
        raise ValueError("INVALID_LOCAL_VENUE_CONFIG")
    return text


def _canonical_bps(value):
    amount = scaled(value, cap=10_000 * UNIT)
    text = encode_valuation(amount)
    # Refuse an input that the current algorithm would silently round
    # when constructing either slippage factor.
    try:
        with localcontext(_venue_arithmetic_context(exact=True)):
            factor = Decimal(text) / Decimal(10_000)
            Decimal(1) + factor
            Decimal(1) - factor
    except DecimalException as exc:
        raise ValueError("INVALID_LOCAL_VENUE_CONFIG") from exc
    return text


@dataclass(frozen=True)
class _LocalVenueConfig:
    venue_id: str
    genesis_cash: Decimal
    slippage_bps: Decimal
    fee_per_order: Decimal

    def row(self):
        return (1, _ident(self.venue_id), _ALGORITHM,
                _canonical_cash(self.genesis_cash, positive=True),
                _canonical_bps(self.slippage_bps),
                _canonical_cash(self.fee_per_order))

    def capture_id(self, *, operation_id, ordinal):
        """Stable derivation, not allocation or proof of evidence capture.

        The owner must persist the operation identity before observation,
        assign stable ordinals and preserve the original envelope.
        """
        if type(ordinal) is not int or not 0 <= ordinal < 2**63:
            raise ValueError("INVALID_LOCAL_VENUE_CAPTURE_ORDINAL")
        wire = json.dumps(("capture-v1", self.row(), _ident(operation_id),
                           ordinal), ensure_ascii=True, separators=(",", ":"))
        return "capture-v1:" + sha256(wire.encode("ascii")).hexdigest()


def _install_local_venue_config(db):
    _require_writer(db)
    db.execute("""CREATE TABLE local_venue_config_v1 (
        version INTEGER PRIMARY KEY CHECK (version=1),
        venue_id TEXT NOT NULL,
        algorithm TEXT NOT NULL CHECK (algorithm='offline-full-fill-cent-v1'),
        genesis_cash TEXT NOT NULL,
        slippage_bps TEXT NOT NULL,
        fee_per_order TEXT NOT NULL
    ) WITHOUT ROWID""")


class _LocalVenueConfiguration:
    def __init__(self, db):
        self._db = db

    def snapshot(self):
        rows = tuple(tuple(r) for r in self._db.execute(
            "SELECT * FROM local_venue_config_v1 LIMIT 2"))
        if not rows:
            return ()
        if len(rows) != 1:
            raise ValueError("INVALID_LOCAL_VENUE_CONFIG")
        row = rows[0]
        if (len(row) != 6 or type(row[0]) is not int or row[0] != 1
                or row[2] != _ALGORITHM
                or any(type(v) is not str or len(v) > 142 for v in row[1:])):
            raise ValueError("INVALID_LOCAL_VENUE_CONFIG")
        try:
            config = _LocalVenueConfig(row[1], *(Decimal(v) for v in row[3:]))
            canonical = config.row()
        except (DecimalException, ValueError) as exc:
            raise ValueError("INVALID_LOCAL_VENUE_CONFIG") from exc
        if canonical != row:
            raise ValueError("INVALID_LOCAL_VENUE_CONFIG")
        return rows

    def bind(self, config):
        """Genesis only, or exact replay; no historical backfill."""
        _require_writer(self._db)
        if type(config) is not _LocalVenueConfig:
            raise ValueError("INVALID_LOCAL_VENUE_CONFIG")
        row = config.row()
        prior = self.snapshot()
        if prior:
            if prior != (row,):
                raise ValueError("LOCAL_VENUE_CONFIG_CONFLICT")
            return False
        if any(self._db.execute("SELECT 1 FROM " + table + " LIMIT 1").fetchone()
               is not None for table in LIFECYCLE_TABLES + QUARANTINE_TABLES):
            raise ValueError("LOCAL_VENUE_CONFIG_LEGACY_EVIDENCE")
        self._db.execute(
            "INSERT INTO local_venue_config_v1 VALUES (?,?,?,?,?,?)", row)
        return True

    def require(self, config):
        """Explicit expected identity and configuration on every reopen."""
        if type(config) is not _LocalVenueConfig:
            raise ValueError("INVALID_LOCAL_VENUE_CONFIG")
        if self.snapshot() != (config.row(),):
            raise ValueError("LOCAL_VENUE_CONFIG_UNVERIFIED")
        # Return verified canonical values for owner-side adapter reconstruction.
        row = config.row()
        return _LocalVenueConfig(row[1], *(Decimal(v) for v in row[3:]))
