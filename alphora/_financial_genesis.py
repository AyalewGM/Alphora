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
                            checkpoint_opening_receipt=None):
    """Explicit genesis only; return no connection or execution capability.

    An explicit synthetic opening receipt selects the provisional checkpoint
    schema. It is not authenticated source evidence or operational enrollment.
    The legacy schema remains available for existing offline fixtures.
    """
    if (not isinstance(path, (str, Path)) or not str(path).strip()
            or str(path).lower().startswith("file:")
            or str(path) == ":memory:" or "\x00" in str(path)
            or not _session_date(session_id)
            or type(venue_config) is not _LocalVenueConfig):
        raise ValueError("INVALID_FINANCIAL_GENESIS")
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
            book = OfflineReservations.__new__(OfflineReservations)
            book._db = db
            book._policy = DEFAULT_RISK_POLICY
            book._dispatch_fence_active = False
            book._initialize_locked(session_id=session_id,
                                    starting_cash=INITIAL_EQUITY,
                                    policy=DEFAULT_RISK_POLICY,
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
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
    finally:
        db.close()
