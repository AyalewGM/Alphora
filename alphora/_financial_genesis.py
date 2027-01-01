"""Internal fresh-store bootstrap for the consolidated local financial owner.

Creates book, ledger and local venue genesis in one transaction. No reopening,
migration of existing files, operational owner, manager wiring, order admission
or broker connectivity. A failed/interrupted claim leaves the file ambiguous;
never remove or retry it as a new portfolio. Trusted directory required.
"""
import os
from pathlib import Path
import sqlite3

from ._financial_connection_policy import verify_financial_connection
from ._financial_operation_receipt import _RECEIPT_DDL
from ._local_settlement_cursor import _install_local_settlement_cursor
from .reservations import OfflineReservations
from .orders import OrderLedger, _session_date
from .risk import DEFAULT_RISK_POLICY, INITIAL_EQUITY
from .session_equity import SessionEquityCheckpoint, _receipt
from .paper_config import PaperRiskConfig
from .broker._local_venue_events import _install_local_venue_events
from .broker._local_venue_lifecycle import _install_local_venue_lifecycle
from .broker._local_venue_quarantine import _install_local_venue_quarantine
from .broker._local_venue_config import (
    _LocalVenueConfig, _LocalVenueConfiguration, _install_local_venue_config,
)


def _create_financial_store(path, *, session_id, venue_config,
                            checkpoint_opening_receipt=None, receipt_bearing=False,
                            capacity_bearing=False, segment_bearing=False):
    """Explicit genesis only; return no connection or execution capability.

    An explicit synthetic opening receipt selects the provisional checkpoint
    schema. Explicit receipt_bearing=True additionally provisions the empty V3
    financial receipt table in that same fresh-store transaction. Neither
    option authenticates enrollment or permits execution. Explicit capacity-bearing
    genesis additionally requires receipt mode and provisions empty reservations.
    It does not authorize consumption or settlement. Legacy fixtures
    retain their original catalogs; existing stores are never migrated.
    Explicit segment_bearing selects a distinct V3 receipt catalog at fresh
    genesis only. Existing operational owners reject that namespace.
    """
    if (not isinstance(path, (str, Path)) or not str(path).strip()
            or str(path).lower().startswith("file:")
            or str(path) == ":memory:" or "\x00" in str(path)
            or not _session_date(session_id)
            or type(venue_config) is not _LocalVenueConfig):
        raise ValueError("INVALID_FINANCIAL_GENESIS")
    if (type(receipt_bearing) is not bool
            or (receipt_bearing and checkpoint_opening_receipt is None)):
        raise ValueError("INVALID_FINANCIAL_GENESIS_RECEIPT_MODE")
    if type(capacity_bearing) is not bool or (capacity_bearing and not receipt_bearing):
        raise ValueError("INVALID_FINANCIAL_GENESIS_CAPACITY_MODE")
    if (type(segment_bearing) is not bool or (segment_bearing and
            (checkpoint_opening_receipt is None or receipt_bearing or capacity_bearing))):
        raise ValueError("INVALID_FINANCIAL_GENESIS_SEGMENT_MODE")
    if checkpoint_opening_receipt is not None:
        _receipt(checkpoint_opening_receipt)
    venue_config.row()
    if venue_config.genesis_cash != INITIAL_EQUITY:
        raise ValueError("INVALID_FINANCIAL_GENESIS")
    # Exclusive claim; existing files, even empty ones, are never accepted.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    db = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=rw",
                         uri=True, timeout=5, isolation_level=None)
    try:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        verify_financial_connection(db)
        db.execute("BEGIN IMMEDIATE")
        try:
            if (db.execute("PRAGMA main.user_version").fetchone() != (0,)
                    or db.execute("SELECT 1 FROM main.sqlite_master LIMIT 1").fetchone()
                    is not None):
                raise ValueError("FINANCIAL_GENESIS_NOT_EMPTY")
            # Use the very same initializers as the legacy constructors,
            # without invoking their independent connection/commit paths.
            book = OfflineReservations._from_bound_connection(
                db, session_id=session_id, policy=DEFAULT_RISK_POLICY)
            book._initialize_locked(session_id=session_id,
                                    starting_cash=INITIAL_EQUITY,
                                    policy=book._policy,
                                    storage_mode="create", fresh_storage=True)
            ledger = OrderLedger.__new__(OrderLedger)
            ledger._db = db
            ledger._session = session_id
            ledger._initialize_locked(session_id=session_id)
            _install_local_venue_events(db)
            _install_local_venue_lifecycle(db)
            _install_local_settlement_cursor(db)
            _install_local_venue_quarantine(db)
            _install_local_venue_config(db)
            config = _LocalVenueConfiguration(db)
            if not config.bind(venue_config):
                raise ValueError("FINANCIAL_GENESIS_CONFIG_NOT_NEW")
            config.require(venue_config)
            snap = book._snapshot()
            ledger._verify()
            if (snap.cash != INITIAL_EQUITY or snap.halted
                    or snap.session_id != session_id or snap.positions
                    or snap.pending or snap.reserved_cash
                    or db.execute("PRAGMA main.foreign_key_check").fetchall()
                    or db.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
                raise ValueError("FINANCIAL_GENESIS_UNVERIFIED")
            if checkpoint_opening_receipt is not None:
                checkpoint = SessionEquityCheckpoint(db)
                expected = checkpoint._bootstrap_in_transaction(
                    session_id, INITIAL_EQUITY, checkpoint_opening_receipt,
                    proven_new_book=True, policy=PaperRiskConfig())
                # The exclusive fresh-file claim and verified empty book, not
                # a caller-supplied boolean, establish this local prerequisite.
                if (book._snapshot() != snap or checkpoint._snapshot_in_transaction() != expected
                        or db.execute("PRAGMA main.foreign_key_check").fetchall()
                        or db.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]):
                    raise ValueError("FINANCIAL_GENESIS_UNVERIFIED")
                ledger._verify()
                config.require(venue_config)
            if segment_bearing:
                from ._segment_receipt_persistence_v3 import _install_segment_receipts_locked
                _install_segment_receipts_locked(db)
            if receipt_bearing:
                _install_financial_receipts(db)
            if capacity_bearing:
                from ._financial_capacity_reservation import _CAPACITY_DDL
                db.execute(_CAPACITY_DDL)
                if (db.execute("SELECT type,name,tbl_name,sql FROM main.sqlite_master "
                               "WHERE name='financial_capacity_reservations_v1'").fetchall()
                        != [("table", "financial_capacity_reservations_v1",
                             "financial_capacity_reservations_v1", _CAPACITY_DDL)]
                        or db.execute("SELECT 1 FROM main.financial_capacity_reservations_v1 "
                                      "LIMIT 1").fetchone() is not None):
                    raise ValueError("FINANCIAL_GENESIS_CAPACITY_UNVERIFIED")
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
    finally:
        db.close()


def _install_financial_receipts(db):
    """Install only an empty trusted-code receipt schema within fresh genesis."""
    if not db.in_transaction:
        raise ValueError("FINANCIAL_GENESIS_TRANSACTION_REQUIRED")
    db.execute(_RECEIPT_DDL)
    if (db.execute("SELECT type,name,tbl_name,sql FROM main.sqlite_master "
                   "WHERE name='financial_operation_receipts_v1'").fetchall()
            != [("table", "financial_operation_receipts_v1",
                 "financial_operation_receipts_v1", _RECEIPT_DDL)]
            or db.execute("SELECT 1 FROM main.financial_operation_receipts_v1 "
                          "LIMIT 1").fetchone() is not None):
        raise ValueError("FINANCIAL_GENESIS_RECEIPTS_UNVERIFIED")
