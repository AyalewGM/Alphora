"""Owner-enrolled one-shot OFFLINE synthetic first-admission experiment.

Not a CLI, server, dispatch authority, or real market observer. A trusted
local launcher supplies immutable manifest bytes and a separately retained
SHA-256. Never derive that digest from the manifest, candidate stores or a
request. This fixed genesis fixture does not allow arbitrary orders or policy.
Trusted directories, trusted process and cooperating writers are assumed.
The launcher must retire enrollment externally before reentry after uncertainty;
coordinated rollback of all stores and trust roots is outside this model.
No automatic retry, recovery, settlement or session rollover.
"""
from datetime import datetime, timezone
from decimal import Decimal as D
from hashlib import sha256
from hmac import compare_digest
import json
from pathlib import Path
import re
import stat
from time import monotonic_ns

from ._financial_capacity_reservation import _capacity_request_digest
from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_preflight import (
    _financial_state_commitment_locked, _reference_financial_catalog,
)
from ._pinned_local_admission import _admit_pinned_first_buy
from .broker._local_venue_config import _LocalVenueConfig
from .paper_config import PaperRiskConfig
from .risk import BuyProposal, INITIAL_EQUITY
from .session_equity import SessionEquityCheckpoint, SessionEquityState

_ERROR = "ENROLLED_SYNTHETIC_FIXTURE_UNVERIFIED"
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_SESSION = "2026-12-16"
_OPENING = "a" * 64
_ORDER = "c" * 64
_CONFIG = _LocalVenueConfig("fixture-venue", D(100000), D(0), D(1))
_NOW = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)


def _file_pin(value):
    if (type(value) is not list or len(value) != 3
            or type(value[0]) is not str or type(value[1]) is not int
            or type(value[2]) is not int or value[1] < 0 or value[2] <= 0):
        raise ValueError(_ERROR)
    path = Path(value[0])
    try:
        if not path.is_absolute() or str(path.resolve(strict=True)) != value[0]:
            raise ValueError(_ERROR)
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode)
                or (info.st_dev, info.st_ino) != tuple(value[1:])):
            raise ValueError(_ERROR)
    except (OSError, RuntimeError) as exc:
        raise ValueError(_ERROR) from exc
    return path


def _load_manifest(raw, trusted_digest):
    if (type(raw) is not bytes or not 0 < len(raw) <= 8192
            or type(trusted_digest) is not str
            or not _DIGEST.fullmatch(trusted_digest)
            or not compare_digest(sha256(raw).hexdigest(), trusted_digest)):
        raise ValueError(_ERROR)
    try:
        doc = json.loads(raw.decode("ascii"))
        canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=True, allow_nan=False).encode("ascii")
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(_ERROR) from exc
    if (type(doc) is not dict or canonical != raw
            or set(doc) != {"fixture", "registry", "authority", "row", "successor"}
            or doc["fixture"] != "offline-genesis-first-buy-v1"):
        raise ValueError(_ERROR)
    row = doc["row"]
    if (type(row) is not list or len(row) != 14
            or type(row[0]) is not int or row[0] != 1
            or row[1:3] != ["portfolio", "authority"] or row[4] != "epoch"
            or row[5] is not None or type(row[9]) is not int or row[9] != 0
            or row[11:] != [None, None, 0] or type(row[13]) is not int
            or type(row[10]) is not str or not _DIGEST.fullmatch(row[10])
            or type(doc["successor"]) is not str
            or not _DIGEST.fullmatch(doc["successor"])
            or doc["successor"] == row[10]):
        raise ValueError(_ERROR)
    return doc


def _run_enrolled_first_fixture(raw, *, trusted_digest):
    """One explicit owner invocation; returns accounting evidence, never dispatch."""
    doc = _load_manifest(raw, trusted_digest)
    row = tuple(doc["row"])

    def check_files():
        registry = _file_pin(doc["registry"])
        authority = _file_pin(doc["authority"])
        store = _file_pin(list(row[6:9]))
        if (str(authority) != row[3]
                or len({tuple(doc["registry"][1:]), tuple(doc["authority"][1:]),
                        row[7:9]}) != 3):
            raise ValueError(_ERROR)
        return registry, store

    registry, store = check_files()
    policy = PaperRiskConfig()
    state = SessionEquityState(
        _SESSION, INITIAL_EQUITY, INITIAL_EQUITY, _OPENING, None,
        0, 0, False, policy, policy.receipt())
    checkpoint = (state, (((1, _SESSION, str(INITIAL_EQUITY), _OPENING),),
                          (), (), ()))
    catalog = _reference_financial_catalog(
        session_id=_SESSION, venue_config=_CONFIG,
        checkpoint_opening_receipt=_OPENING, receipt_bearing=True,
        capacity_bearing=True)
    reservation = dict(revision=0, session=_SESSION, policy="r1",
                       order=_ORDER, attempt="attempt", shares=100,
                       other_receipts=1, other_rows=0, other_bytes=0,
                       max_cell=128, admission_digest="a" * 64)
    request = _capacity_request_digest(
        portfolio=row[1], authority=row[2], epoch=row[4], prior=row[10],
        operation="op", **reservation)
    deadline = monotonic_ns() + 60_000_000_000

    def observe(scope):
        # Called only after durable PENDING and predecessor verification.
        # No positions/market data in this genesis-only fixture: exact local
        # ledger and checkpoint equality are the enrolled evidence.
        check_files()
        with _open_enrolled_financial_connection(
                str(store), device=row[7], inode=row[8]) as db:
            db.execute("BEGIN")
            current = SessionEquityCheckpoint(db)
            if (_financial_state_commitment_locked(db, catalog) != row[10]
                    or current._snapshot_in_transaction() != state
                    or current._immutable_history() != checkpoint[1]):
                raise ValueError(_ERROR)
        if monotonic_ns() >= deadline:
            raise ValueError(_ERROR)
        return scope, True

    return _admit_pinned_first_buy(
        registry, expected_row=row, expected_catalog=catalog, operation="op",
        expected=doc["successor"], trusted_request_digest=request,
        checkpoint_pin=checkpoint, venue_config=_CONFIG, reservation=reservation,
        proposal=BuyProposal("SPY", D(100), D(50), D(48)), fee_budget=D(1),
        now=_NOW, observe=observe, observation_deadline_ns=deadline,
        loss_token="observation-loss")
