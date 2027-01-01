"""Read-only preflight of a complete local financial store.

No registration, repair, migration, continuity proof, manager capability or
execution permission. Callers must not treat success as operational admission.
"""
from collections import Counter
from functools import partial
from contextlib import closing, contextmanager
from pathlib import Path
import hashlib
import json
import sqlite3
from tempfile import TemporaryDirectory

from ._financial_genesis import _create_financial_store
from ._financial_connection_policy import verify_financial_connection
from ._scoped_financial_transaction import _scoped_financial_write
from ._local_fill_evidence import _require_posted_full_fill_concordance_locked
from ._local_settlement_cursor import (
    _SettlementCursor, _observed_rows, _verify_posted_ids,
    _require_replay_matches_book, _require_journal_prefix,
)
from .broker._local_venue_lifecycle import _LocalVenueLifecycle
from .reservations import OfflineReservations
from .orders import OrderLedger
from .risk import DEFAULT_RISK_POLICY, INITIAL_EQUITY
from .session_equity import SessionEquityCheckpoint, SessionEquityState, _receipt
from .paper_config import PaperRiskConfig
from .broker._local_venue_config import _LocalVenueConfiguration


def _catalog(db):
    return (
        db.execute("PRAGMA main.user_version").fetchone(),
        db.execute("PRAGMA main.application_id").fetchone(),
        tuple(db.execute(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_master "
            "ORDER BY type,name,tbl_name")),
    )


def _preflight_existing_financial_store(path, *, session_id, venue_config,
                                        settled_policy_revision=None,
                                        checkpoint_opening_receipt=None,
                                        receipt_bearing=False):
    """Reject incomplete or incompatible stores without repairing target rows.

    Compare the entire catalog to a fresh reference built by trusted current
    code, never by the target's metadata. Read a single target snapshot.
    A trusted directory and separately pinned identity/revision are still
    required. SQLite may manage WAL/SHM sidecars; no target SQL writes.
    With an explicit settled_policy_revision, also require exact paired full
    fill receipts and the complete observed settlement cursor in this snapshot.
    An explicit checkpoint receipt selects the provisional genesis catalog
    and checks its revision-zero identity and exact pristine store contents.
    Explicit receipt_bearing=True includes an empty operation receipt table
    in the independent reference and pristine-row comparison. Neither mode
    grants operational authority or externally authenticated continuity.
    The default remains structural inspection
    for unresolved-history recovery, never operational readiness.
    """
    if (not isinstance(path, (str, Path)) or not str(path).strip()
            or str(path).lower().startswith("file:")
            or str(path) == ":memory:" or "\x00" in str(path)):
        raise ValueError("INVALID_FINANCIAL_PREFLIGHT_PATH")
    target = Path(path).absolute().as_uri() + "?mode=ro"
    expected, genesis_rows = _reference_financial_evidence(
        session_id=session_id, venue_config=venue_config,
        checkpoint_opening_receipt=checkpoint_opening_receipt,
        receipt_bearing=receipt_bearing)
    with closing(sqlite3.connect(target, uri=True, timeout=5,
                                 isolation_level=None)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        _require_financial_snapshot_locked(
            db, expected, session_id=session_id, venue_config=venue_config,
            settled_policy_revision=settled_policy_revision)
        if checkpoint_opening_receipt is not None:
            _require_provisional_checkpoint_genesis(
                db, session_id=session_id, opening_receipt=checkpoint_opening_receipt)
            _require_pristine_genesis_rows(db, genesis_rows)
        db.execute("ROLLBACK")


def _require_provisional_checkpoint_genesis(db, *, session_id, opening_receipt):
    """Cold inspection of revision-zero checkpoint only; no risk authority."""
    _receipt(opening_receipt)
    state = SessionEquityCheckpoint(db)._snapshot_in_transaction()
    if (state.session_id != session_id or state.opening_receipt != opening_receipt
            or state.opening_equity != INITIAL_EQUITY or state.last_equity != INITIAL_EQUITY
            or state.policy != PaperRiskConfig() or state.revision != 0
            or state.observations != 0 or state.halted):
        raise ValueError("FINANCIAL_CHECKPOINT_GENESIS_MISMATCH")


def _genesis_table_query(name):
    # Identifiers come only from the independently built reference catalog.
    return 'SELECT * FROM main."' + name.replace('"', '""') + '"'



# Versioned, exact SQLite storage evidence; this is not authentication.
_FINANCIAL_COMMITMENT_VERSION = b"alphora-financial-state-v1"
# Conservative internal evidence budget, not an operationally tuned limit.
# A larger history must fail closed; never hash a truncated prefix.
_COMMITMENT_MAX_ROWS = 100_000
_COMMITMENT_MAX_ENCODED_BYTES = 32 * 1024 * 1024
_COMMITMENT_MAX_CELL_UNITS = 256 * 1024


def _commitment_row(row):
    def cell(value):
        if value is None:
            return ["null", None]
        if type(value) is int:
            return ["integer", str(value)]
        if type(value) in (str, bytes) and len(value) > _COMMITMENT_MAX_CELL_UNITS:
            raise ValueError("FINANCIAL_COMMITMENT_BUDGET_EXCEEDED")
        if type(value) is str:
            return ["text", value]
        if type(value) is bytes:
            return ["blob", value.hex()]
        # Never silently round or normalize a REAL financial value.
        raise ValueError("FINANCIAL_COMMITMENT_STORAGE_TYPE")

    return json.dumps([cell(value) for value in row], ensure_ascii=True,
                      separators=(",", ":"), allow_nan=False).encode("ascii")


def _financial_state_evidence_locked(db, expected_catalog, *, domain="full"):
    """Hash all catalog entries and table row multisets on one transaction.

    The catalog must come from trusted reference code. The caller owns the
    transaction and must separately verify financial invariants and pin the
    commitment outside the financial store. No authorization, recovery,
    mutation, new connection or external I/O. Exact decimal TEXT is preserved
    verbatim (even equivalent rewrites differ); REAL storage is rejected.
    Implicit rowids, filesystem identity, SQLite page layout and journal mode
    are not represented. V1 sorts encoded rows in memory per table; large
    history performance is not yet accepted. Fixed row/cell/encoded-byte
    budgets reject oversized evidence without returning a partial digest.
    They do not bound SQLite read cost, Python object overhead or wall time.
    """
    if (not db.in_transaction or db.row_factory is not None
            or db.text_factory is not str or [row[1] for row in db.execute(
                "PRAGMA database_list")] != ["main"]):
        raise ValueError("FINANCIAL_COMMITMENT_TRANSACTION_REQUIRED")
    actual = _catalog(db)
    if actual != expected_catalog:
        raise ValueError("FINANCIAL_STORE_SCHEMA_MISMATCH")
    # The registry commitment remains full-state. V2 receipt content uses
    # a separate domain so the receipt never contains its own full-state hash.
    omitted = ()
    version = _FINANCIAL_COMMITMENT_VERSION
    if domain in ("receipt-content-v3", "receipt-economics-v3"):
        from ._segment_receipt_persistence_v3 import _require_segment_catalog
        _require_segment_catalog(actual)
        omitted = ("financial_operation_receipts_v3",)
        version = (b"alphora-financial-receipt-content-v3" if domain == "receipt-content-v3"
                   else b"alphora-financial-receipt-economics-v3")
        if domain == "receipt-economics-v3":
            omitted += _CHECKPOINT_WRITE_TABLES
    elif domain != "full":
        from ._receipt_persistence_v2 import _require_v2_catalog
        _require_v2_catalog(actual)
        omitted = ("financial_operation_receipts_v2",)
        if domain == "receipt-content-v2":
            version = b"alphora-financial-receipt-content-v2"
        elif domain == "receipt-economics-v2":
            version = b"alphora-financial-receipt-economics-v2"
            omitted += _CHECKPOINT_WRITE_TABLES
        else:
            raise ValueError("FINANCIAL_COMMITMENT_DOMAIN_UNSUPPORTED")
    digest = hashlib.sha256()
    encoded_bytes = 0
    total_rows = 0

    def charge(payload):
        nonlocal encoded_bytes
        encoded_bytes += len(payload) + 8
        if encoded_bytes > _COMMITMENT_MAX_ENCODED_BYTES:
            raise ValueError("FINANCIAL_COMMITMENT_BUDGET_EXCEEDED")

    def frame(payload, *, charged=False):
        if not charged:
            charge(payload)
        digest.update(len(payload).to_bytes(8, "big"))
        digest.update(payload)

    frame(version)
    frame(_commitment_row(actual[0]))
    frame(_commitment_row(actual[1]))
    frame(str(len(actual[2])).encode("ascii"))
    for entry in actual[2]:
        frame(_commitment_row(entry))
    for kind, name, _, _ in actual[2]:
        if kind != "table" or name in omitted:
            continue
        frame(_commitment_row((name,)))
        rows = []
        for row in db.execute(_genesis_table_query(name)):
            total_rows += 1
            if total_rows > _COMMITMENT_MAX_ROWS:
                raise ValueError("FINANCIAL_COMMITMENT_BUDGET_EXCEEDED")
            encoded = _commitment_row(row)
            charge(encoded)
            rows.append(encoded)
        rows.sort()
        frame(str(len(rows)).encode("ascii"))
        for row in rows:
            frame(row, charged=True)
    if not db.in_transaction:
        raise ValueError("FINANCIAL_COMMITMENT_TRANSACTION_REQUIRED")
    return digest.hexdigest(), total_rows, encoded_bytes


def _financial_state_commitment_locked(db, expected_catalog):
    # Preserve the exact V1 commitment and existing caller contract.
    return _financial_state_evidence_locked(db, expected_catalog)[0]


def _require_financial_capacity_locked(db, expected_catalog, *,
                                       additional_rows, additional_encoded_bytes):
    """Check a conservative successor envelope against the exact V1 framing.

    The protected owner must supply independently derived nonnegative upper
    bounds for ALL outstanding obligations, successor receipts, halt writes,
    row-count frame growth, and any enlarged or inserted values. No credit
    for deletions. Call under the owner's serialized write transaction.
    This only measures headroom; it is not durable reservation, authentication,
    admission permission, or a replacement for the final exact commitment.
    Unbounded obligations must not be admitted by a future caller.
    """
    if (type(additional_rows) is not int or additional_rows < 0
            or type(additional_encoded_bytes) is not int
            or additional_encoded_bytes < 0):
        raise ValueError("FINANCIAL_CAPACITY_ENVELOPE_INVALID")
    commitment, rows, encoded_bytes = _financial_state_evidence_locked(
        db, expected_catalog)
    if (rows + additional_rows > _COMMITMENT_MAX_ROWS
            or encoded_bytes + additional_encoded_bytes
            > _COMMITMENT_MAX_ENCODED_BYTES):
        raise ValueError("FINANCIAL_COMMITMENT_BUDGET_EXCEEDED")
    return commitment, rows, encoded_bytes


def _require_pristine_genesis_rows(db, expected_rows):
    """Compare all canonical rows, including empty journals and guard state.

    Only for cold provisional genesis inspection after exact catalog checks.
    No proof of absence of prior use: an exact stale restore could still pass.
    """
    for name, expected in expected_rows:
        actual = Counter(db.execute(_genesis_table_query(name) + " LIMIT ?",
                                    (sum(expected.values()) + 1,)))
        if actual != expected:
            raise ValueError("FINANCIAL_PROVISIONAL_GENESIS_ROWS_MISMATCH")


def _reference_financial_catalog(*, session_id, venue_config,
                                 checkpoint_opening_receipt=None,
                                 receipt_bearing=False, capacity_bearing=False,
                                 segment_bearing=False):
    """Build the trusted catalog outside the target financial write lock."""
    catalog, _ = _reference_financial_evidence(
        session_id=session_id, venue_config=venue_config,
        checkpoint_opening_receipt=checkpoint_opening_receipt,
        receipt_bearing=receipt_bearing, capacity_bearing=capacity_bearing,
        segment_bearing=segment_bearing)
    return catalog


def _reference_financial_evidence(*, session_id, venue_config,
                                  checkpoint_opening_receipt=None,
                                  receipt_bearing=False, capacity_bearing=False,
                                  segment_bearing=False):
    """Capture pristine rows only for the explicit provisional genesis path."""
    with TemporaryDirectory() as directory:
        reference = Path(directory) / "reference.db"
        _create_financial_store(reference, session_id=session_id,
                                venue_config=venue_config,
                                checkpoint_opening_receipt=checkpoint_opening_receipt,
                                receipt_bearing=receipt_bearing,
                                capacity_bearing=capacity_bearing, segment_bearing=segment_bearing)
        with closing(sqlite3.connect(reference.as_uri() + "?mode=ro",
                                     uri=True)) as db:
            catalog = _catalog(db)
            rows = ()
            if checkpoint_opening_receipt is not None:
                rows = tuple((name, Counter(db.execute(_genesis_table_query(name))))
                             for kind, name, _, _ in catalog[2] if kind == "table")
            return catalog, rows


def _require_financial_snapshot_locked(db, expected, *, session_id, venue_config,
                                       settled_policy_revision=None):
    """Reuse the cold preflight checks on the caller's single transaction.

    For a writer, call through the scoped owner's read-only check after
    acquiring BEGIN IMMEDIATE. No independent connection, transaction control,
    repair or admission authority. The caller supplies the trusted reference
    and must establish connection ownership, protected history, pending-order
    concordance and risk authority separately.
    """
    if (not db.in_transaction or [row[1] for row in db.execute(
            "PRAGMA database_list")] != ["main"]):
        raise ValueError("FINANCIAL_PREFLIGHT_TRANSACTION_REQUIRED")
    if _catalog(db) != expected:
        raise ValueError("FINANCIAL_STORE_SCHEMA_MISMATCH")
    if (db.execute("PRAGMA main.foreign_key_check").fetchall()
            or db.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
        raise ValueError("FINANCIAL_STORE_INTEGRITY_UNVERIFIED")
    meta = dict(db.execute("SELECT key,value FROM main.book_meta"))
    if (set(meta) != {"session_id", "starting_cash", "cash", "halted", "risk_policy"}
            or meta["session_id"] != session_id
            or meta["starting_cash"] != str(INITIAL_EQUITY)
            or meta["risk_policy"] != DEFAULT_RISK_POLICY.fingerprint()):
        raise ValueError("FINANCIAL_STORE_BOOK_IDENTITY_MISMATCH")
    book = OfflineReservations._from_bound_connection(
        db, session_id=session_id, policy=DEFAULT_RISK_POLICY)
    book._guard_state()
    book_snapshot = book._snapshot()
    ledger = OrderLedger.__new__(OrderLedger)
    ledger._db = db
    ledger._session = session_id
    ledger._verify()
    _LocalVenueConfiguration(db).require(venue_config)
    if settled_policy_revision is not None:
        venue = _LocalVenueLifecycle(db)
        _require_posted_full_fill_concordance_locked(
            db, ledger, venue, expected_session=session_id,
            expected_policy_revision=settled_policy_revision)
        # Do not infer posted cursor progress from matching aggregates.
        # Verify every tuple against the same observed snapshot, including
        # a genuinely empty history. This does not authenticate continuity.
        cursor = _SettlementCursor(db)
        observed = _observed_rows(venue, session_id, settled_policy_revision)
        _require_journal_prefix(cursor, venue, observed)
        replay = _verify_posted_ids(cursor, observed)
        _require_replay_matches_book(replay, book_snapshot)


_CHECKPOINT_COMPONENT = "session_checkpoint"
_CHECKPOINT_WRITE_TABLES = (
    "session_equity_checkpoint", "session_equity_marks",
    "session_equity_halt_events",
)


def _checkpoint_evidence_locked(checkpoint):
    return checkpoint._snapshot_in_transaction(), checkpoint._immutable_history()


def _require_checkpoint_pin(checkpoint, pin):
    if _checkpoint_evidence_locked(checkpoint) != pin:
        raise ValueError("FINANCIAL_CHECKPOINT_PIN_MISMATCH")


def _require_checkpoint_continuation(checkpoint, pin):
    old, history = pin
    current, actual = _checkpoint_evidence_locked(checkpoint)
    # The existing settled book is single-session. No rollover or policy
    # changes are authorized by this seam. Retain all prior evidence.
    if (current.session_id != old.session_id
            or current.opening_equity != old.opening_equity
            or current.opening_receipt != old.opening_receipt
            or current.policy != old.policy
            or current.policy_receipt != old.policy_receipt
            or current.revision < old.revision
            or (old.halted and not current.halted)
            or actual[0] != history[0] or actual[2] != history[2]
            or actual[1][:len(history[1])] != history[1]
            or actual[3][:len(history[3])] != history[3]):
        raise ValueError("FINANCIAL_CHECKPOINT_CONTINUITY_MISMATCH")


@contextmanager
def _verified_settled_financial_write(db, snapshots, write_tables, *,
                                      session_id, venue_config,
                                      settled_policy_revision, checkpoint_pin=None,
                                      commit_fence=None, capacity_admission_pins=None):
    """Compose connection policy and full settled preflight before yielding.

    For an exclusively owned, trusted local connection only. The reference
    is built outside the target lock, the connection policy is checked before
    SQL handlers or BEGIN, and the full preflight runs on the actual writer.
    This is a restricted manager integration seam, not an admission authority:
    callers still owe protected operation enrollment, pending-order/risk
    checks, operation-specific final invariants and uncertain-outcome recovery.
    An explicit trusted-caller (state, immutable_history) pin selects the
    checkpoint-bearing catalog and registers the existing checkpoint as a
    component of this same transaction. It is not authenticated continuity,
    mark provenance, a BUY veto, a rollover, or runtime dispatch authority.

    An explicit, catalog-bound V3 fence requires the checkpoint and trusted
    request digest. Register and append its provisional receipt BEFORE any
    caller mutation/final checkpoint. Forward the fence to the same scoped
    writer; do not nest this mode in the V2 epoch. The caller must still
    independently authenticate enrollment and stage the expected successor,
    reserve capacity, finalize and enforce durable PENDING/LOSS at admission.
    Optional independently classified capacity pins select a distinct fresh
    catalog and bind actual CREATED BUY orders/holds to reservations. This
    admission-only mode cannot settle, release capacity or dispatch. It is not
    authentication and cannot replace the eventual typed recovery protocol.
    This restricted composition is not an operational manager or recovery path.
    """
    receipt_bearing = commit_fence is not None
    capacity_bearing = capacity_admission_pins is not None
    if capacity_bearing and not receipt_bearing:
        raise ValueError("FINANCIAL_V3_COMPOSITION_UNVERIFIED")
    if receipt_bearing:
        from ._financial_operation_registry import _StagedCommitFence
        if (type(commit_fence) is not _StagedCommitFence
                or checkpoint_pin is None
                or commit_fence._expected_catalog is None
                or commit_fence._trusted_request_digest is None):
            raise ValueError("FINANCIAL_V3_COMPOSITION_UNVERIFIED")
        # Reserved settlement and SELL-admission tokens belong exclusively
        # to their typed owners, even if capacity pins are omitted. A generic
        # receipt-only successor cannot establish economics or prove a share
        # reservation. Keep the first BUY admission composition unchanged.
        operation = commit_fence._state[2]
        if operation in ("settle", "settle-sell"):
            raise ValueError("FINANCIAL_TYPED_SETTLEMENT_REQUIRED")
        if operation == "admit-sell":
            raise ValueError("FINANCIAL_TYPED_SELL_ADMISSION_REQUIRED")
    if (type(settled_policy_revision) is not str
            or not settled_policy_revision.strip()):
        raise ValueError("FINANCIAL_SETTLED_POLICY_REQUIRED")
    opening_receipt = None
    if checkpoint_pin is not None:
        if (type(checkpoint_pin) is not tuple or len(checkpoint_pin) != 2
                or type(checkpoint_pin[0]) is not SessionEquityState
                or type(checkpoint_pin[1]) is not tuple
                or len(checkpoint_pin[1]) != 4
                or any(type(rows) is not tuple for rows in checkpoint_pin[1])):
            raise ValueError("INVALID_FINANCIAL_CHECKPOINT_PIN")
        state, history = checkpoint_pin
        if (state.session_id != session_id
                or state.opening_equity != INITIAL_EQUITY
                or state.policy != PaperRiskConfig() or history[2]):
            raise ValueError("UNSUPPORTED_FINANCIAL_CHECKPOINT_PIN")
        opening_receipt = _receipt(state.opening_receipt)
        if _CHECKPOINT_COMPONENT in snapshots or _CHECKPOINT_COMPONENT in write_tables:
            raise ValueError("FINANCIAL_CHECKPOINT_COMPONENT_RESERVED")
        checkpoint = SessionEquityCheckpoint(db)
        snapshots = {**snapshots, _CHECKPOINT_COMPONENT:
                     lambda: _checkpoint_evidence_locked(checkpoint)}
        write_tables = {**write_tables, _CHECKPOINT_COMPONENT: _CHECKPOINT_WRITE_TABLES}
    expected = _reference_financial_catalog(
        session_id=session_id, venue_config=venue_config,
        checkpoint_opening_receipt=opening_receipt,
        receipt_bearing=receipt_bearing, capacity_bearing=capacity_bearing)
    if receipt_bearing:
        from ._financial_operation_receipt import (
            _append_receipt_locked, _receipt_history_locked,
        )
        receipt_component = "operation_receipt"
        if (commit_fence._expected_catalog != expected
                or receipt_component in snapshots
                or receipt_component in write_tables):
            raise ValueError("FINANCIAL_V3_COMPOSITION_UNVERIFIED")
        snapshots = {**snapshots, receipt_component:
                     lambda: _receipt_history_locked(db, expected)}
        write_tables = {**write_tables, receipt_component:
                        ("financial_operation_receipts_v1",)}
    if capacity_bearing:
        from ._financial_capacity_reservation import (
            _capacity_history_locked, _require_created_buy_capacity_locked,
        )
        component = "capacity_reservation"
        if component in snapshots or component in write_tables:
            raise ValueError("FINANCIAL_V3_COMPOSITION_UNVERIFIED")
        snapshots = {**snapshots, component: lambda: _capacity_history_locked(db, expected)}
        write_tables = {**write_tables, component: ("financial_capacity_reservations_v1",)}
    verify_financial_connection(db)
    with _scoped_financial_write(
            db, snapshots, write_tables, commit_fence=commit_fence,
            capacity_catalog=expected if capacity_bearing else None,
            capacity_admission_pins=capacity_admission_pins) as tx:
        tx.check(_require_financial_snapshot_locked, db, expected,
                 session_id=session_id, venue_config=venue_config,
                 settled_policy_revision=settled_policy_revision)
        if checkpoint_pin is not None:
            tx.check(_require_checkpoint_pin, checkpoint, checkpoint_pin)
            tx.require_at_commit(_require_checkpoint_continuation,
                                 checkpoint, checkpoint_pin)
        if capacity_bearing:
            tx.require_at_commit(_require_created_buy_capacity_locked, db, expected,
                                 session=session_id, policy=settled_policy_revision)
            # The scoped owner has already validated the append-only pin
            # pair. New admissions must not bypass checkpoint LOSS merely
            # by using individually checked book/ledger writes instead of
            # the typed pair helper. Preserve existing holds on a LOSS:
            # do not require CLEAR for a transaction with no new admission.
            if capacity_admission_pins[0] != capacity_admission_pins[1]:
                from ._local_buy_admission import _require_checkpoint_buy_veto
                tx.require_at_commit(_require_checkpoint_buy_veto, tx, db, session_id)
        if receipt_bearing:
            revision, prior, operation, _ = commit_fence._state
            portfolio, authority, epoch = commit_fence._identity
            tx.apply(receipt_component, partial(
                _append_receipt_locked, db, expected,
                portfolio=portfolio, authority=authority, epoch=epoch,
                revision=revision, prior=prior, operation=operation,
                request_digest=commit_fence._trusted_request_digest))
        yield tx


@contextmanager
def _epoch_checkpoint_financial_write(
        db, snapshots, write_tables, *, epoch, session_id, venue_config,
        settled_policy_revision, checkpoint_pin):
    """Compose the existing one-shot epoch and checkpoint-aware writer.

    Restricted local composition, not runtime authority. The caller must
    establish the protected registry and initial financial-store identity
    outside the restoration domain and supply an independently trusted
    checkpoint pin. This prototype retains first-use filesystem identity
    and the last committed exact state in the in-process epoch only. It
    rejects cold substitution and rollback, not live path replacement,
    initial-store spoofing, registry rollback or restart. No legacy
    fallback, dispatch, adapter I/O, replay, session rollover
    or clean-restart recovery. All results remain provisional until both
    scopes have exited normally.

    A failure (including one after the financial COMMIT) poisons the epoch.
    It does NOT prove that the financial transaction rolled back: a durable
    CREATED intent or other obligation may require reconciliation. Do not
    retry under a new epoch or release obligations on an exception.
    """
    from ._execution_epoch import _ActiveEpoch

    if type(epoch) is not _ActiveEpoch:
        raise ValueError("FINANCIAL_ACTIVE_EPOCH_REQUIRED")
    # Registry -> authority -> financial writer. Keep the outer lock and
    # in-process poison check through the inner commit acknowledgement.
    with epoch.clear_scope():
        if checkpoint_pin is None:
            raise ValueError("FINANCIAL_CHECKPOINT_PIN_REQUIRED")
        rows = db.execute("PRAGMA database_list").fetchall()
        if len(rows) != 1 or rows[0][1] != "main" or not rows[0][2]:
            raise ValueError("FINANCIAL_EPOCH_STORE_REQUIRED")
        path = Path(rows[0][2]).resolve(strict=True)
        if path.samefile(epoch._registry) or path.samefile(epoch._path):
            raise ValueError("FINANCIAL_EPOCH_STORE_ALIAS")
        def store_identity():
            info = path.stat()
            return path, info.st_dev, info.st_ino

        identity = store_identity()
        prior = epoch._financial_continuity
        if prior is not None and prior[0] != identity:
            raise ValueError("FINANCIAL_EPOCH_STORE_IDENTITY_MISMATCH")
        with _verified_settled_financial_write(
                db, snapshots, write_tables, session_id=session_id,
                venue_config=venue_config,
                settled_policy_revision=settled_policy_revision,
                checkpoint_pin=checkpoint_pin) as tx:
            tx.check(epoch._check)
            # The writer already compared this catalog to a trusted
            # reference under the same transaction.
            catalog = tx.check(_catalog, db)
            before = tx.check(_financial_state_commitment_locked, db, catalog)
            if prior is not None and prior[1] != before:
                raise ValueError("FINANCIAL_EPOCH_STATE_CONTINUITY_MISMATCH")
            if store_identity() != identity:
                raise ValueError("FINANCIAL_EPOCH_STORE_IDENTITY_MISMATCH")
            yield tx
            tx.check(epoch._check)
            after = tx.check(_financial_state_commitment_locked, db, catalog)
            if store_identity() != identity:
                raise ValueError("FINANCIAL_EPOCH_STORE_IDENTITY_MISMATCH")
        # Advance only after a normally acknowledged COMMIT, still inside
        # the serialized epoch. Later failure poisons it, not the commit.
        if store_identity() != identity:
            raise ValueError("FINANCIAL_EPOCH_STORE_IDENTITY_MISMATCH")
        epoch._financial_continuity = (identity, after)
        # clear_scope also checks poison and registry identity on exit.
        # If that check fails after COMMIT, retain the committed obligations.
