"""Private precondition for reconciliation of one incurred synthetic BUY under LOSS.

No write, staging, retry, finalization, admission, or dispatch. The future
posting owner must repeat these checks under its own financial/authority/
registry locks and consume a distinct one-shot reconciliation fence. This
observation is not a transferable permit. Trusted owner pins are supplied
by the owner manifest reader, never minted from the candidate stores.
"""
from contextlib import closing

from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_registry import _read, _store
from ._financial_preflight import (
    _financial_state_commitment_locked, _require_financial_snapshot_locked,
    _require_provisional_checkpoint_genesis,
)
from ._independent_veto_prepare import _identity, _open, _read_locked
from ._pinned_local_settlement import (
    _operation_identity, _require, _require_incurred_first_buy_predecessor_locked,
)
from .broker._local_venue_lifecycle import _LocalVenueLifecycle
from .orders import FillView, OrderLedger
from .reservations import OfflineReservations
from .risk import DEFAULT_RISK_POLICY


def _verify_loss_incurred_predecessor(
        registry, authority, *, expected_row, expected_catalog, expected,
        trusted_request_digest, required_loss, session_id, venue_config,
        opening_receipt, evidence, fill):
    """Bind dual durable LOSS and the actual unposted receipt, without DML.

    Only a never-started operation is supported; any previous PENDING or
    consumed attempt requires a different independently accepted recovery
    contract. The original enrollment row must be externally pinned.
    """
    op = _operation_identity(expected_row, expected, expected_catalog,
                             trusted_request_digest)
    loss = _identity(required_loss)
    _require(type(evidence) is dict and type(fill) is FillView
             and str(authority) == expected_row[3])
    evidence = evidence.copy()
    scope = evidence.get("scope")
    identity = (op["portfolio"], op["authority"], op["epoch"])
    _require(type(scope) is tuple and len(scope) == 5
             and scope[:4] == (*identity, session_id)
             and evidence.get("prior") == op["prior"]
             and evidence.get("revision") == 1
             and venue_config.slippage_bps == 0
             and fill.fee == venue_config.fee_per_order)
    loss_row = expected_row[:5] + (loss,) + expected_row[6:]
    with _open_enrolled_financial_connection(
            op["store"], device=expected_row[7], inode=expected_row[8]) as db:
        db.execute("BEGIN IMMEDIATE")
        with closing(_open(authority)) as veto:
            veto.execute("BEGIN IMMEDIATE")
            _require(_read_locked(veto, identity[0], identity[1], 1)
                     == (1, "PENDING", loss))
            with closing(_open(registry)) as reg:
                reg.execute("BEGIN IMMEDIATE")
                _require(_read(reg, identity) == loss_row)
                _store(registry, loss_row, op["store"])
                _require(_financial_state_commitment_locked(db, expected_catalog)
                         == op["prior"])
                _require_financial_snapshot_locked(
                    db, expected_catalog, session_id=session_id,
                    venue_config=venue_config)
                _require_provisional_checkpoint_genesis(
                    db, session_id=session_id, opening_receipt=opening_receipt)
                book = OfflineReservations.__new__(OfflineReservations)
                book._db, book._policy = db, DEFAULT_RISK_POLICY
                book._dispatch_fence_active = False
                ledger = OrderLedger.__new__(OrderLedger)
                ledger._db, ledger._session = db, session_id
                receipt, snapshot, _ = _require_incurred_first_buy_predecessor_locked(
                    db, book, ledger, _LocalVenueLifecycle(db), expected_catalog,
                    trusted_request_digest=trusted_request_digest,
                    expected_receipt=fill, **evidence)
                # This slice does not settle a book already halted internally.
                # External LOSS remains latched even with a genesis checkpoint.
                _require(not snapshot.halted and receipt == fill)
                _require(db.total_changes == veto.total_changes == reg.total_changes == 0)
                _require(_read_locked(veto, identity[0], identity[1], 1)
                         == (1, "PENDING", loss) and _read(reg, identity) == loss_row)
                # No token, transaction, or mutable state escapes these locks.
                return None
