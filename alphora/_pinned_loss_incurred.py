"""Private precondition for reconciliation of one incurred synthetic BUY under LOSS.

No write, staging, retry, finalization, admission, or dispatch. The future
posting owner must repeat these checks under its own financial/authority/
registry locks and consume a distinct one-shot reconciliation fence. This
observation is not a transferable permit. Trusted owner pins are supplied
by the owner manifest reader, never minted from the candidate stores.
"""
from contextlib import closing, contextmanager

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
                # Admit only a clean reconciliation guard. A persisted book
                # halt may coexist with the independently authenticated LOSS
                # predecessor; CHECKING/FATAL is a separate unresolved state.
                _require(book._guard_state()[0] == "CLEAR" and receipt == fill
                         and snapshot.halted == (book._meta("halted") == "1"))
                _require(db.total_changes == veto.total_changes == reg.total_changes == 0)
                _require(_read_locked(veto, identity[0], identity[1], 1)
                         == (1, "PENDING", loss) and _read(reg, identity) == loss_row)
                # No token, transaction, or mutable state escapes these locks.
                return None


class _LossIncurredCommitFence:
    """One-shot, exact synthetic receipt posting fence under dual sticky LOSS.

    The owner authenticates all pins independently. Only the fixed first
    incurred BUY is supported. The durable consumed marker is published
    BEFORE exposing provisional financial writes, while the financial and
    V2 locks are held. An interrupted attempt is never retried. This is not
    an admission/dispatch fence or an installed operational entry point.
    Trusted directories and cooperating writers remain prerequisites.
    """

    def __init__(self, registry, authority, *, expected_row, expected_catalog,
                 expected, trusted_request_digest, required_loss, session_id,
                 venue_config, opening_receipt, evidence, fill, path_pins):
        from ._enrolled_synthetic_fixture import _file_pin
        self.op = _operation_identity(expected_row, expected, expected_catalog,
                                      trusted_request_digest)
        self.identity = (self.op["portfolio"], self.op["authority"], self.op["epoch"])
        self.loss = _identity(required_loss)
        self.registry, self.authority = registry, authority
        self.row = expected_row[:5] + (self.loss,) + expected_row[6:]
        self.consumed = self.row[:11] + ("settle", expected, 1)
        self.catalog, self.expected, self.request = expected_catalog, expected, trusted_request_digest
        self.session, self.config, self.opening = session_id, venue_config, opening_receipt
        _require(type(evidence) is dict and type(fill) is FillView
                 and str(authority) == expected_row[3]
                 and type(path_pins) is tuple and len(path_pins) == 2
                 and _file_pin(list(path_pins[0])) == registry
                 and _file_pin(list(path_pins[1])) == authority)
        self.path_pins = path_pins
        self.evidence, self.fill = evidence.copy(), fill
        scope = self.evidence.get("scope")
        _require(type(scope) is tuple and len(scope) == 5
                 and scope[:4] == (*self.identity, session_id)
                 and self.evidence.get("prior") == self.op["prior"]
                 and self.evidence.get("revision") == 1
                 and venue_config.slippage_bps == 0 and fill.fee == venue_config.fee_per_order)
        self.db, self.history, self.used = None, None, False
        self._halted_fill_used = False

    def _require_observation_fresh(self):
        # This narrow fence does not authorize market observations. Recheck
        # immutable owner file identities at the common COMMIT seam.
        from ._enrolled_synthetic_fixture import _file_pin
        _require(_file_pin(list(self.path_pins[0])) == self.registry
                 and _file_pin(list(self.path_pins[1])) == self.authority
                 and _file_pin(list(self.row[6:9])) is not None)

    def _require_connection(self, db):
        self._require_observation_fresh()
        _require(db.in_transaction and db.execute("PRAGMA database_list").fetchall()
                 == [(0, "main", self.op["store"])])

    def _authority_locked(self, veto):
        self._require_observation_fresh()
        _require(_read_locked(veto, *self.identity[:2], 1) == (1, "PENDING", self.loss))

    def _registry_locked(self, reg, expected_row):
        self._require_observation_fresh()
        _require(_read(reg, self.identity) == expected_row)
        _store(self.registry, expected_row, self.op["store"])

    def _require_unconsumed(self, db):
        from ._financial_operation_receipt import _receipt_history_locked
        _require(self.db is None and not self.used)
        self._require_connection(db)
        with closing(_open(self.authority)) as veto:
            veto.execute("BEGIN IMMEDIATE")
            self._authority_locked(veto)
            with closing(_open(self.registry)) as reg:
                reg.execute("BEGIN IMMEDIATE")
                self._registry_locked(reg, self.row)
                _require(_financial_state_commitment_locked(db, self.catalog) == self.op["prior"])
                _require_financial_snapshot_locked(db, self.catalog, session_id=self.session,
                                                   venue_config=self.config)
                _require_provisional_checkpoint_genesis(db, session_id=self.session,
                                                        opening_receipt=self.opening)
                book = OfflineReservations.__new__(OfflineReservations)
                book._db, book._policy = db, DEFAULT_RISK_POLICY
                book._dispatch_fence_active = False
                ledger = OrderLedger.__new__(OrderLedger)
                ledger._db, ledger._session = db, self.session
                receipt, snapshot, _ = _require_incurred_first_buy_predecessor_locked(
                    db, book, ledger, _LocalVenueLifecycle(db), self.catalog,
                    trusted_request_digest=self.request, expected_receipt=self.fill,
                    **self.evidence)
                _require(receipt == self.fill and book._guard_state()[0] == "CLEAR"
                         and snapshot.halted == (book._meta("halted") == "1"))
                history = _receipt_history_locked(db, self.catalog)
                _require(len(history) == 1 and history[0][1:4] == self.identity
                         and db.total_changes == veto.total_changes == reg.total_changes == 0)
                cursor = reg.execute(
                    "UPDATE main.veto_registry_v3 SET operation='settle', expected=?, commit_started=1 "
                    "WHERE id=1 AND revision=1 AND commitment=? AND veto=? "
                    "AND operation IS NULL AND expected IS NULL AND commit_started=0",
                    (self.expected, self.op["prior"], self.loss))
                _require(cursor.rowcount == 1 and reg.total_changes == 1)
                self._registry_locked(reg, self.consumed)
                self._authority_locked(veto)
                reg.commit()
            with closing(_open(self.registry)) as reg:
                reg.execute("BEGIN IMMEDIATE")
                self._registry_locked(reg, self.consumed)
                self._authority_locked(veto)
        self.db, self.history = db, history

    def _authorize_halted_book_fill(self, book, intent_id, fill_id, qty,
                                    price, fee, expected_order):
        """One exact book write, only after durable fence consumption.

        Trusted private owner contract, not protection against arbitrary
        Python/SQL. The outer transaction verifies the pinned successor
        and retains both independent LOSS latches around COMMIT.
        """
        _require(type(book) is OfflineReservations and self.db is book._db
                 and self.history is not None and not self.used
                 and not self._halted_fill_used)
        self._require_connection(book._db)
        _require(book._meta("halted") == "1"
                 and book._guard_state()[0] == "CLEAR"
                 and book._meta("session_id") == self.session
                 and expected_order is not None
                 and (intent_id, fill_id, qty, price, fee) ==
                 (self.fill.client_order_id, self.fill.fill_id,
                  self.fill.qty, self.fill.price, self.fill.fee)
                 and intent_id == self.evidence["source"][0][2])
        self._halted_fill_used = True

    @contextmanager
    def hold(self, db):
        from ._financial_operation_receipt import _receipt_history_locked, _receipt_row
        _require(not self.used and self.db is db and self.history is not None)
        self.used = True
        self._require_connection(db)
        with closing(_open(self.authority)) as veto:
            veto.execute("BEGIN IMMEDIATE")
            self._authority_locked(veto)
            with closing(_open(self.registry)) as reg:
                reg.execute("BEGIN IMMEDIATE")
                self._registry_locked(reg, self.consumed)
                _require(_financial_state_commitment_locked(db, self.catalog) == self.expected)
                receipt = _receipt_row(**{k: v for k, v in self.op.items() if k != "store"},
                                       request_digest=self.request)
                _require(_receipt_history_locked(db, self.catalog) == (*self.history, receipt))
                yield
                self._registry_locked(reg, self.consumed)
                self._authority_locked(veto)


def _post_loss_incurred_first_buy(registry, authority, **pins):
    """Fixed typed synthetic posting, not general authority to trade under LOSS."""
    from functools import partial
    from ._financial_capacity_reservation import _capacity_history_locked
    from ._financial_operation_finalization import _finalize_committed_operation
    from ._financial_operation_receipt import _append_receipt_locked, _receipt_history_locked
    from ._financial_preflight import _checkpoint_evidence_locked
    from ._local_settlement_cursor import (
        _SettlementCursor, _cursor_settlement_scope, _apply_cursor_bound_full_fill_locked,
    )
    from ._scoped_financial_transaction import _scoped_financial_write
    from .session_equity import SessionEquityCheckpoint

    fence = _LossIncurredCommitFence(registry, authority, **pins)
    op, catalog, evidence, fill = fence.op, fence.catalog, fence.evidence, fence.fill
    source = evidence["source"]
    scope = evidence["scope"]
    order_id = source[0][2]
    admission = ((1, evidence["trusted_admission_request"]),)
    with _open_enrolled_financial_connection(
            op["store"], device=fence.row[7], inode=fence.row[8]) as db:
        book = OfflineReservations.__new__(OfflineReservations)
        book._db, book._policy = db, DEFAULT_RISK_POLICY
        book._dispatch_fence_active = False
        ledger = OrderLedger.__new__(OrderLedger)
        ledger._db, ledger._session = db, fence.session
        venue, cursor = _LocalVenueLifecycle(db), _SettlementCursor(db)
        checkpoint = SessionEquityCheckpoint(db)
        reads, tables = _cursor_settlement_scope(book, ledger, venue, cursor)
        reads["session_checkpoint"] = lambda: _checkpoint_evidence_locked(checkpoint)
        tables["session_checkpoint"] = ()
        reads["operation_receipt"] = lambda: _receipt_history_locked(db, catalog)
        tables["operation_receipt"] = ("financial_operation_receipts_v1",)
        reads["capacity_reservation"] = lambda: _capacity_history_locked(db, catalog)
        tables["capacity_reservation"] = ()
        with _scoped_financial_write(
                db, reads, tables, commit_fence=fence, capacity_catalog=catalog,
                capacity_admission_pins=(admission, admission)) as tx:
            tx.check(_require_financial_snapshot_locked, db, catalog,
                     session_id=fence.session, venue_config=fence.config)
            tx.require_at_commit(_require_provisional_checkpoint_genesis, db,
                                 session_id=fence.session, opening_receipt=fence.opening)
            receipt, initial, original_capacity = tx.check(
                _require_incurred_first_buy_predecessor_locked, db, book, ledger, venue,
                catalog, trusted_request_digest=fence.request, expected_receipt=fill,
                **evidence)
            tx.check(_require, book._guard_state()[0] == "CLEAR"
                     and initial.halted == (book._meta("halted") == "1"))
            original_venue = tx.check(venue.snapshot)
            tx.apply("operation_receipt", partial(
                _append_receipt_locked, db, catalog, portfolio=op["portfolio"],
                authority=op["authority"], epoch=op["epoch"], revision=1,
                prior=op["prior"], operation="settle", request_digest=fence.request))
            result, snapshot = _apply_cursor_bound_full_fill_locked(
                tx, book, ledger, venue, cursor, order_id,
                terminal_event_id=source[1][1], expected_session=scope[3],
                expected_policy_revision=scope[4], expected_receipt=receipt,
                now=receipt.occurred_at)
            tx.require_at_commit(lambda: _require(
                venue.snapshot() == original_venue
                and _capacity_history_locked(db, catalog) == original_capacity
                and ledger._order_row(order_id) == result and book._snapshot() == snapshot
                and result.status == "FILLED" and result.filled == receipt.qty
                and snapshot.halted == initial.halted
                and (book._meta("halted") == "1") == initial.halted
                and book._guard_state()[0] == "CLEAR"
                and not snapshot.pending and not snapshot.reserved_cash))
    # Finalization is only metadata reconciliation of the exact committed
    # successor, never a financial replay. Both LOSS latches remain set.
    fence._require_observation_fresh()
    final = _finalize_committed_operation(
        registry, **op, expected_catalog=catalog, expected=fence.expected,
        request_digest=fence.request, expected_enrollment=fence.row[:5] + fence.row[6:9],
        required_loss=fence.loss)
    return result, snapshot, final
