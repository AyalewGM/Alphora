"""Inert, transactional paper session-equity checkpoint contract (P0 #42).

Not wired to PaperSessionRunner or the OMS. Callers must first attest
reconciled book/ledger/venue state, verified and complete marks, calendar
identity and pending-order state. Synthetic receipts are not market provenance.
No public API, broker access, or unattended multi-session execution.
"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import (Decimal as D, Context, DecimalException, DivisionByZero,
                     Inexact, InvalidOperation, Overflow, ROUND_HALF_EVEN,
                     localcontext)
from itertools import count
import json
import re
import sqlite3

from .paper_config import PaperRiskConfig
from .risk import DAILY_LOSS_FRACTION

_RECEIPT = re.compile(r"[a-f0-9]{64}\Z")
_CENT = D("0.01")
_SAVEPOINT_SEQUENCE = count()
# Never inherit caller traps, exponent limits or rounding for persisted evidence.
_CHECKPOINT_CONTEXT = Context(prec=80, rounding=ROUND_HALF_EVEN,
                              Emin=-999999, Emax=999999, clamp=0,
                              traps=[InvalidOperation, DivisionByZero, Overflow, Inexact])


# The exact released prototype DDL is the version discriminator. Do not
# infer write capability from a readable row or the global PRAGMA user_version.
_HALT_SCHEMA_V1 = """CREATE TABLE session_equity_halt_events (
                session_id TEXT PRIMARY KEY,
                reason TEXT NOT NULL CHECK(reason IN ('LOSS','MANUAL')),
                revision INTEGER NOT NULL CHECK(revision >= 1),
                mark_receipt TEXT
            )"""
_HALT_SCHEMA_V2 = """CREATE TABLE session_equity_halt_events (
                session_id TEXT NOT NULL,
                reason TEXT NOT NULL CHECK(reason IN ('LOSS','MANUAL','FATAL')),
                revision INTEGER NOT NULL CHECK(revision >= 1),
                mark_receipt TEXT,
                PRIMARY KEY (session_id, reason)
            )"""
# New stores record both sides of the transition explicitly. V1 remains
# readable/writable with its original equal-close contract; no silent migration.
# V2 still requires equal equity until the protected transition owner exists.
_ROLLOVER_SCHEMA_V1 = """CREATE TABLE session_equity_rollovers (
            ordinal INTEGER PRIMARY KEY CHECK(ordinal >= 1),
            previous_session TEXT NOT NULL, next_session TEXT NOT NULL UNIQUE,
            previous_mark_receipt TEXT NOT NULL, opening_receipt TEXT NOT NULL,
            opening_equity TEXT NOT NULL, revision INTEGER NOT NULL,
            opening_source_receipt TEXT
        )"""
_ROLLOVER_SCHEMA_V2 = """CREATE TABLE session_equity_rollovers (
            ordinal INTEGER PRIMARY KEY CHECK(ordinal >= 1),
            previous_session TEXT NOT NULL, next_session TEXT NOT NULL UNIQUE,
            previous_mark_receipt TEXT NOT NULL, opening_receipt TEXT NOT NULL,
            opening_equity TEXT NOT NULL, revision INTEGER NOT NULL,
            opening_source_receipt TEXT,
            receipt_version INTEGER NOT NULL CHECK(receipt_version = 2),
            previous_close_equity TEXT NOT NULL
        )"""

_HALT_TRIGGERS = (
    """CREATE TRIGGER session_equity_halts_no_update
                BEFORE UPDATE ON session_equity_halt_events
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_HALT'); END""",
    """CREATE TRIGGER session_equity_halts_no_delete
                BEFORE DELETE ON session_equity_halt_events
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_HALT'); END""",
)


def _schema_sql(sql):
    # Normalize formatting only; unknown constraints/columns remain unknown.
    return " ".join(sql.split()) if type(sql) is str else None


def _session(value):
    if type(value) is not str or len(value) != 10:
        raise ValueError("INVALID_EXCHANGE_SESSION")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("INVALID_EXCHANGE_SESSION") from exc
    if parsed.isoformat() != value:
        raise ValueError("INVALID_EXCHANGE_SESSION")
    return parsed


def _amount(value, *, positive=False):
    if type(value) is not D or not value.is_finite():
        raise ValueError("INVALID_SESSION_EQUITY")
    try:
        with localcontext(_CHECKPOINT_CONTEXT):
            if value < 0 or (positive and value <= 0) or value != value.quantize(_CENT):
                raise ValueError("INVALID_SESSION_EQUITY")
    except DecimalException as exc:
        raise ValueError("INVALID_SESSION_EQUITY") from exc
    return value


def _receipt(value):
    if type(value) is not str or not _RECEIPT.fullmatch(value):
        raise ValueError("INVALID_SESSION_RECEIPT")
    return value


@dataclass(frozen=True)
class SessionEquityState:
    session_id: str
    opening_equity: D
    last_equity: D
    opening_receipt: str
    last_mark_receipt: str | None
    revision: int
    observations: int
    halted: bool
    policy: PaperRiskConfig
    policy_receipt: str
    permanent_veto_reason: str | None = None
    permanent_veto_revision: int | None = None


def _policy_record(value):
    """Bound and canonically fingerprint an inert policy before persistence.

    Proposal values are NOT proof of an applied or authorized policy. The
    eventual book owner must supply authenticated effective-policy evidence.
    """
    if type(value) is not PaperRiskConfig:
        raise ValueError("INVALID_SESSION_POLICY")
    scalars = (value.starting_equity_usd, value.risk_per_trade_fraction,
               value.max_instrument_fraction, value.daily_loss_fraction)
    for number in scalars:
        if type(number) is not D or not number.is_finite():
            raise ValueError("INVALID_SESSION_POLICY")
        parts = number.as_tuple()
        if len(parts.digits) > 64 or not -64 <= parts.exponent <= 64:
            raise ValueError("INVALID_SESSION_POLICY")
    try:
        wire = value.to_wire()
        if any(len(wire[name]) > 64 for name in
               ("starting_equity_usd", "risk_per_trade_fraction",
                "max_instrument_fraction", "daily_loss_fraction")):
            raise ValueError("INVALID_SESSION_POLICY")
        checked = PaperRiskConfig.from_wire(wire)
        if checked != value or checked.daily_loss_fraction > DAILY_LOSS_FRACTION:
            raise ValueError("INVALID_SESSION_POLICY")
        literal = json.dumps(wire, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True)
        if len(literal) > 384:
            raise ValueError("INVALID_SESSION_POLICY")
        return literal, checked.receipt(), checked
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("INVALID_SESSION_POLICY") from exc


class SessionEquityCheckpoint:
    """One durable state row in the SAME SQLite connection as the paper book.

    Operations use BEGIN IMMEDIATE, or join the caller's current transaction;
    the owning OMS must eventually atomically bind its own session revision.
    An isolated checkpoint alone cannot authorize rollover or BUY dispatch.
    """

    def __init__(self, db: sqlite3.Connection):
        if not isinstance(db, sqlite3.Connection):
            raise ValueError("INVALID_SESSION_DATABASE")
        self._db = db

    @contextmanager
    def _atomic(self, *, read_only=False):
        # A checkpoint may share the owning book's transaction. Roll back
        # *this operation's* partial writes even if its caller catches an
        # exception and later commits unrelated book work.
        own = not self._db.in_transaction
        savepoint = None if own else f"alphora_session_checkpoint_{next(_SAVEPOINT_SEQUENCE)}"
        entry_acknowledged = False
        try:
            # Entry acknowledgements can fail after SQLite executed BEGIN
            # or SAVEPOINT. Include entry in the same recovery boundary as
            # release/commit; otherwise an unexpected transaction escapes.
            if own:
                self._db.execute("BEGIN IMMEDIATE")
            else:
                # Generated internally, never user-controlled SQL.
                self._db.execute(f"SAVEPOINT {savepoint}")
            entry_acknowledged = True
            if not read_only:
                from ._financial_transaction import _reject_unsupported_receipt_store
                _reject_unsupported_receipt_store(self._db)
            yield
            if own:
                self._db.execute("COMMIT")
            else:
                self._db.execute(f"RELEASE SAVEPOINT {savepoint}")
        except BaseException as original:
            # SQLite authorizer denial at entry is a known non-execution,
            # not an uncertain acknowledgement. The enclosing scoped owner
            # has already latched the denial and must perform its own
            # rollback. Do not attempt unauthorized cleanup or close its
            # shared connection. All other entry errors remain uncertain.
            if (not own and not entry_acknowledged
                    and isinstance(original, sqlite3.DatabaseError)
                    and getattr(original, "sqlite_errorcode", None) == sqlite3.SQLITE_AUTH):
                raise
            if own:
                # COMMIT can complete before its acknowledgement raises.
                # Do not mask that uncertainty with a second error from
                # ROLLBACK on an already closed transaction. The original
                # exception is not proof of no effect: reopen and verify
                # durable evidence before classifying or replaying.
                try:
                    if self._db.in_transaction:
                        self._db.execute("ROLLBACK")
                except BaseException as rollback:
                    # Neither failed state inspection nor an unacknowledged
                    # rollback proves that provisional changes are gone.
                    # Discard the connection and preserve the first error.
                    original.add_note(
                        f"Checkpoint rollback/state check failed: {rollback!r}")
                    try:
                        self._db.close()
                    except BaseException as close_error:
                        original.add_note(
                            f"Checkpoint connection close failed: {close_error!r}")
                        raise original from close_error
            else:
                try:
                    self._db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self._db.execute(f"RELEASE SAVEPOINT {savepoint}")
                except BaseException as cleanup:
                    # RELEASE may already have removed the savepoint. A
                    # failed cleanup cannot prove the operation was undone.
                    # Abort the entire still-provisional outer transaction
                    # rather than leave effects available for caller COMMIT.
                    original.add_note(
                        f"Checkpoint savepoint cleanup failed: {cleanup!r}")
                    try:
                        if self._db.in_transaction:
                            self._db.execute("ROLLBACK")
                    except BaseException as rollback:
                        # If rollback cannot be acknowledged, discard the
                        # connection. The trusted caller must recover using
                        # fresh durable evidence, never retry blindly.
                        original.add_note(
                            f"Outer checkpoint rollback failed: {rollback!r}")
                        try:
                            self._db.close()
                        except BaseException as close_error:
                            original.add_note(
                                f"Checkpoint connection close failed: {close_error!r}")
                            raise original from close_error
            raise

    def bootstrap(self, session_id, opening_equity, opening_receipt, *,
                  proven_new_book=False, policy=None):
        """Inert standalone checkpoint bootstrap; not operational enrollment."""
        with self._atomic():
            return self._bootstrap_in_transaction(
                session_id, opening_equity, opening_receipt,
                proven_new_book=proven_new_book, policy=policy)

    def _bootstrap_in_transaction(self, session_id, opening_equity, opening_receipt, *,
                                  proven_new_book=False, policy=None):
        """Provision provisionally inside a trusted fresh-store owner's transaction.

        No BEGIN, SAVEPOINT, COMMIT or ROLLBACK here. The owner must verify
        pristine book identity and poison/rollback on any exception. The
        boolean is NOT authenticated enrollment or permission to dispatch.
        """
        self._require_owner_transaction()
        _session(session_id)
        _amount(opening_equity, positive=True)
        _receipt(opening_receipt)
        # The approved $100k/2% settings remain defaults. A *new* paper
        # portfolio may request tighter limits or different starting capital;
        # neither setting can silently reconfigure an existing SQLite book.
        with localcontext(_CHECKPOINT_CONTEXT):
            policy_text, policy_hash, checked = _policy_record(
                PaperRiskConfig() if policy is None else policy)
        if opening_equity != checked.starting_equity_usd:
            raise ValueError("INVALID_SESSION_STARTING_EQUITY")
        if proven_new_book is not True:
            raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
        self._require_no_attached_databases()
        self._require_no_temp_objects()
        if self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='session_equity_checkpoint'").fetchone():
            raise ValueError("SESSION_CHECKPOINT_EXISTS")
        self._db.execute("""CREATE TABLE session_equity_checkpoint (
            id INTEGER PRIMARY KEY CHECK(id=1),
            session_id TEXT NOT NULL, opening_equity TEXT NOT NULL,
            last_equity TEXT NOT NULL, opening_receipt TEXT NOT NULL,
            last_mark_receipt TEXT, revision INTEGER NOT NULL,
            observations INTEGER NOT NULL, halted INTEGER NOT NULL,
            policy_json TEXT NOT NULL, policy_receipt TEXT NOT NULL
        )""")
        # The new-portfolio policy is immutable. Any later authorized
        # effective-policy change requires its own audited OMS migration.
        self._db.execute("""CREATE TRIGGER session_equity_policy_no_update
            BEFORE UPDATE OF policy_json,policy_receipt
            ON session_equity_checkpoint
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_POLICY'); END""")
        # Append-only session mark receipts share the book's transaction.
        # A previously used receipt must not overwrite any newer mark.
        self._db.execute("""CREATE TABLE session_equity_marks (
            session_id TEXT NOT NULL, receipt TEXT NOT NULL,
            equity TEXT NOT NULL, observation_number INTEGER NOT NULL
                CHECK(observation_number >= 1),
            revision INTEGER NOT NULL CHECK(revision >= 1),
            PRIMARY KEY (session_id, receipt),
            UNIQUE (session_id, observation_number)
        )""")
        self._db.execute("""CREATE TRIGGER session_equity_marks_no_update
            BEFORE UPDATE ON session_equity_marks
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_MARK'); END""")
        self._db.execute("""CREATE TRIGGER session_equity_marks_no_delete
            BEFORE DELETE ON session_equity_marks
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_MARK'); END""")

        # Anchor the original session and every rollover separately from
        # the mutable active checkpoint. A later revision may NEVER
        # change the opening equity or session ID without a linked
        # final-mark transition. These local witnesses do not authenticate
        # operator authority or external market/calendar provenance.
        self._db.execute("""CREATE TABLE session_equity_genesis (
            id INTEGER PRIMARY KEY CHECK(id=1),
            session_id TEXT NOT NULL, opening_equity TEXT NOT NULL,
            opening_receipt TEXT NOT NULL
        )""")
        self._db.execute("""CREATE TRIGGER session_equity_genesis_no_update
            BEFORE UPDATE ON session_equity_genesis
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_GENESIS'); END""")
        self._db.execute("""CREATE TRIGGER session_equity_genesis_no_delete
            BEFORE DELETE ON session_equity_genesis
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_GENESIS'); END""")
        self._db.execute(_ROLLOVER_SCHEMA_V2)
        self._db.execute("""CREATE TRIGGER session_equity_rollovers_no_update
            BEFORE UPDATE ON session_equity_rollovers
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_ROLLOVER'); END""")
        self._db.execute("""CREATE TRIGGER session_equity_rollovers_no_delete
            BEFORE DELETE ON session_equity_rollovers
            BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_ROLLOVER'); END""")
        self._db.execute("INSERT INTO session_equity_genesis VALUES(1,?,?,?)",
                         (session_id, str(opening_equity), opening_receipt))
        # First loss and first permanent veto are distinct witnesses.
        # A later permanent veto must not be lost behind an earlier LOSS.
        self._db.execute(_HALT_SCHEMA_V2)
        for trigger in _HALT_TRIGGERS:
            self._db.execute(trigger)
        self._db.execute("INSERT INTO session_equity_checkpoint VALUES"
                         "(1,?,?,?,?,NULL,0,0,0,?,?)",
                         (session_id, str(opening_equity), str(opening_equity),
                          opening_receipt, policy_text, policy_hash))
        expected = SessionEquityState(
            session_id, opening_equity, opening_equity, opening_receipt,
            None, 0, 0, False, checked, policy_hash)
        return self._require_written_state(
            expected, (((1, session_id, str(opening_equity), opening_receipt),),
                       (), (), ()))

    def _rollover_schema_version(self):
        row = self._db.execute(
            "SELECT sql FROM main.sqlite_master "
            "WHERE type='table' AND name='session_equity_rollovers'").fetchone()
        actual = _schema_sql(row[0]) if row is not None else None
        if actual == _schema_sql(_ROLLOVER_SCHEMA_V2):
            return 2
        if actual == _schema_sql(_ROLLOVER_SCHEMA_V1):
            return 1
        raise ValueError("SESSION_CHECKPOINT_CORRUPT")

    def _halt_schema_version(self):
        try:
            row = self._db.execute(
                "SELECT sql FROM main.sqlite_master "
                "WHERE type='table' AND name='session_equity_halt_events'"
            ).fetchone()
        except sqlite3.Error as exc:
            raise ValueError("SESSION_CHECKPOINT_CORRUPT") from exc
        if row is None:
            # Preserve the existing missing-witness corruption contract.
            raise ValueError("SESSION_CHECKPOINT_CORRUPT")
        actual = _schema_sql(row[0])
        if actual == _schema_sql(_HALT_SCHEMA_V2):
            return 2
        if actual == _schema_sql(_HALT_SCHEMA_V1):
            return 1
        raise ValueError("SESSION_CHECKPOINT_SCHEMA_UNKNOWN")

    def _require_halt_schema(self):
        if self._halt_schema_version() != 2:
            raise ValueError("SESSION_CHECKPOINT_SCHEMA_MIGRATION_REQUIRED")

    def migrate_halt_schema(self):
        """Explicit offline maintenance for the known v1 checkpoint only.

        No implicit bootstrap or upgrade on read. The trusted maintenance
        owner must exclusively own the connection and quiesce all OMS users.
        Not an authorization, dispatch operation or recovery of missing vetoes.
        """
        if self._db.in_transaction:
            raise ValueError("SESSION_SCHEMA_MAINTENANCE_TRANSACTION_REQUIRED")
        with self._atomic():
            self._require_no_attached_databases()
            version = self._halt_schema_version()
            # Maintenance is deliberately closed to TEMP objects: they can
            # shadow unqualified evidence reads or add connection-local
            # triggers against main tables. Do not touch such connections.
            if self._db.execute("SELECT 1 FROM temp.sqlite_master LIMIT 1").fetchone():
                raise ValueError("SESSION_SCHEMA_MAINTENANCE_TEMP_OBJECTS")
            actual_triggers = {
                _schema_sql(row[0]) for row in self._db.execute(
                    "SELECT sql FROM main.sqlite_master WHERE type='trigger' "
                    "AND tbl_name='session_equity_halt_events'")
            }
            if actual_triggers != {_schema_sql(sql) for sql in _HALT_TRIGGERS}:
                raise ValueError("SESSION_CHECKPOINT_SCHEMA_UNKNOWN")
            # Refuse custom indexes rather than silently discard their semantics.
            if self._db.execute(
                    "SELECT 1 FROM main.sqlite_master WHERE type='index' "
                    "AND tbl_name='session_equity_halt_events' AND sql IS NOT NULL"
            ).fetchone():
                raise ValueError("SESSION_CHECKPOINT_SCHEMA_UNKNOWN")
            with localcontext(_CHECKPOINT_CONTEXT):
                before = self._read_evidence()
            if version == 2:
                return before
            # DROP TABLE may implicitly DELETE rows and cascade to child
            # tables. Reject every incoming FK, including when enforcement
            # is disabled and when the reference uses different identifier case.
            # The v2 composite key also cannot preserve arbitrary v1 child keys.
            try:
                incoming = self._db.execute(
                    'SELECT m.name FROM main.sqlite_master AS m '
                    "JOIN pragma_foreign_key_list(m.name, 'main') AS f "
                    'WHERE m.type=\'table\' AND f."table" = ? COLLATE NOCASE LIMIT 1',
                    ("session_equity_halt_events",)
                ).fetchone()
            except sqlite3.Error as exc:
                raise ValueError("SESSION_CHECKPOINT_SCHEMA_UNKNOWN") from exc
            if incoming:
                raise ValueError("SESSION_SCHEMA_MAINTENANCE_INCOMING_FK")
            self._verify_maintenance_integrity()
            rows = self._db.execute(
                "SELECT session_id,reason,revision,mark_receipt "
                "FROM main.session_equity_halt_events"
            ).fetchall()
            # v1 could only have one first witness, never a FATAL. Do not
            # invent a missing permanent incident or alter the old revision.
            if len(rows) > 1 or any(row[1] not in ("LOSS", "MANUAL") for row in rows):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            self._db.execute("DROP TABLE main.session_equity_halt_events")
            self._db.execute(_HALT_SCHEMA_V2)
            self._db.executemany(
                "INSERT INTO session_equity_halt_events "
                "(session_id,reason,revision,mark_receipt) VALUES (?,?,?,?)", rows)
            for trigger in _HALT_TRIGGERS:
                self._db.execute(trigger)
            after = self._read()
            if after != before:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            self._verify_maintenance_integrity()
            return after

    def _verify_maintenance_integrity(self):
        # Whole-main database checks are offline maintenance only, never part
        # of the order admission hot path. Do not toggle FK enforcement.
        try:
            if (self._db.execute("PRAGMA main.foreign_key_check").fetchone()
                    or self._db.execute("PRAGMA main.integrity_check").fetchall()
                    != [("ok",)]):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
        except sqlite3.Error as exc:
            raise ValueError("SESSION_CHECKPOINT_CORRUPT") from exc

    def _require_no_attached_databases(self):
        # Missing main evidence must never resolve to an attached schema.
        # Check under the same transaction before reads or writes. TEMP is
        # separately validated; maintenance may initialize an empty TEMP DB.
        if any(row[1] not in ("main", "temp")
               for row in self._db.execute("PRAGMA database_list")):
            raise ValueError("SESSION_CHECKPOINT_ATTACHED_DATABASE")

    def _require_no_temp_objects(self):
        # Unqualified evidence SQL must never resolve to connection-local
        # shadow tables, views or triggers. Match the maintenance restriction.
        # Reading temp.sqlite_master itself initializes a TEMP database on a
        # clean connection. Avoid changing connection state during verification.
        if any(row[1] == "temp" for row in self._db.execute("PRAGMA database_list")):
            if self._db.execute("SELECT 1 FROM temp.sqlite_master LIMIT 1").fetchone():
                raise ValueError("SESSION_CHECKPOINT_TEMP_OBJECTS")

    def _read(self):
        self._require_no_attached_databases()
        self._require_no_temp_objects()
        self._require_halt_schema()
        # Policy decoding also uses Decimal operations; isolate the whole read.
        with localcontext(_CHECKPOINT_CONTEXT):
            return self._read_evidence()

    def _read_evidence(self):
        try:
            rows = self._db.execute("SELECT * FROM session_equity_checkpoint").fetchall()
            if len(rows) != 1:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            (key, sid, opening, last, opening_hash, mark_hash,
             revision, observations, halted, policy_text, policy_hash) = rows[0]
            _session(sid)
            # SQLite accepts arbitrary text despite TEXT affinity. Bound stored
            # Decimal representations before parsing/multiplication: an oversized
            # or malformed persisted amount is corrupt, never a clean risk state.
            if (type(opening) is not str or type(last) is not str
                    or len(opening) > 64 or len(last) > 64):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            opening = _amount(D(opening), positive=True)
            last = _amount(D(last))
            if type(policy_text) is not str or len(policy_text) > 384:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            policy_literal, expected_hash, effective = _policy_record(
                PaperRiskConfig.from_wire(json.loads(policy_text)))
            _receipt(policy_hash)
            if policy_literal != policy_text or expected_hash != policy_hash:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            _receipt(opening_hash)
            if mark_hash is not None:
                _receipt(mark_hash)
            if (key != 1 or type(revision) is not int or revision < 0
                    or type(observations) is not int or observations < 0
                    or halted not in (0, 1) or type(halted) is not int
                    or (observations == 0) != (mark_hash is None)
                    or revision < observations
                    or (revision == 0 and opening != effective.starting_equity_usd)):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            # No observation may change the opening mark. Once a verified mark
            # reaches the inclusive 2% loss floor, the halt must be durable;
            # a stored unhalted row below that floor is never trusted.
            with localcontext(_CHECKPOINT_CONTEXT):
                floor = opening * (D(1) - effective.daily_loss_fraction)
            if ((observations == 0 and last != opening)
                    or (observations > 0 and last <= floor and halted == 0)):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            # Recheck the full durable per-session receipt sequence. Missing,
            # contradictory, out-of-order, or truncated rows fail closed.
            history = self._db.execute(
                "SELECT receipt,equity,observation_number,revision FROM session_equity_marks "
                "WHERE session_id=? ORDER BY observation_number", (sid,)).fetchall()
            if len(history) != observations:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            active_mark_revisions = []
            prior_breach = False
            first_breach = None  # (first offending receipt, mark ordinal)
            for index, (past_receipt, past_equity, ordinal, mark_revision) in enumerate(
                    history, start=1):
                _receipt(past_receipt)
                if (type(ordinal) is not int or ordinal != index
                        or type(mark_revision) is not int or mark_revision < 1
                        or type(past_equity) is not str or len(past_equity) > 64):
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                active_mark_revisions.append(mark_revision)
                parsed_equity = _amount(D(past_equity))
                if parsed_equity <= floor:
                    prior_breach = True
                    if first_breach is None:
                        first_breach = (past_receipt, index)
                if index == observations and (past_receipt != mark_hash
                                              or parsed_equity != last):
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")

            # Validate the whole session-open chain, including previous
            # sessions' final marks. Checking only the current receipt history
            # would permit a stale/forged opening baseline after rollover.
            genesis = self._db.execute(
                "SELECT id,session_id,opening_equity,opening_receipt "
                "FROM session_equity_genesis").fetchall()
            if len(genesis) != 1:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            g_key, chain_session, chain_opening_text, chain_receipt = genesis[0]
            if (g_key != 1 or type(chain_opening_text) is not str
                    or len(chain_opening_text) > 64):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            _session(chain_session)
            _receipt(chain_receipt)
            chain_opening = _amount(D(chain_opening_text), positive=True)
            if chain_opening != effective.starting_equity_usd:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            rollover_version = self._rollover_schema_version()
            version_fields = ("receipt_version,previous_close_equity"
                              if rollover_version == 2 else "1,NULL")
            transitions = self._db.execute(
                "SELECT ordinal,previous_session,next_session,"
                "previous_mark_receipt,opening_receipt,opening_equity,revision,"
                "opening_source_receipt," + version_fields +
                " FROM session_equity_rollovers ORDER BY ordinal").fetchall()
            historical_observations = 0
            prior_revision = -1
            retained_identities = {chain_receipt}
            unknown_source = False
            known_source = False
            for index, (ordinal, previous, following, final_receipt,
                        next_receipt, next_equity_text, transition_revision,
                        source_receipt, receipt_version, previous_close_text) in enumerate(
                            transitions, start=1):
                if (type(ordinal) is not int or ordinal != index
                        or previous != chain_session
                        or _session(following) <= _session(previous)
                        or type(transition_revision) is not int
                        or not prior_revision < transition_revision <= revision
                        or type(next_equity_text) is not str
                        or len(next_equity_text) > 64):
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                _receipt(final_receipt)
                _receipt(next_receipt)
                next_equity = _amount(D(next_equity_text), positive=True)
                prior_marks = self._db.execute(
                    "SELECT receipt,equity,observation_number,revision "
                    "FROM session_equity_marks WHERE session_id=? "
                    "ORDER BY observation_number", (previous,)).fetchall()
                if not prior_marks:
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                with localcontext(_CHECKPOINT_CONTEXT):
                    previous_floor = chain_opening * (
                        D(1) - effective.daily_loss_fraction)
                for mark_index, (prior_receipt, prior_equity_text, number,
                                 mark_revision) in enumerate(
                        prior_marks, start=1):
                    if (type(number) is not int or number != mark_index
                            or type(mark_revision) is not int
                            or mark_revision != (historical_observations
                                                 + index - 1 + mark_index)
                            or type(prior_equity_text) is not str
                            or len(prior_equity_text) > 64):
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                    _receipt(prior_receipt)
                    # Genesis receipt is reserved even before the first source-aware rollover.
                    if index == 1 and prior_receipt == chain_receipt:
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                    if (known_source or source_receipt is not None) and prior_receipt in retained_identities:
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                    prior_equity = _amount(D(prior_equity_text))
                    # No previously breached session may have rolled over.
                    if prior_equity <= previous_floor:
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                # The V2 close is separately persisted and must agree with
                # the exact retained final mark; neither side may be inferred
                # from the other. Gap authorization is deliberately NOT added.
                if (type(receipt_version) is not int
                        or receipt_version != rollover_version):
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                if rollover_version == 2:
                    if (type(previous_close_text) is not str
                            or len(previous_close_text) > 64
                            or _amount(D(previous_close_text), positive=True)
                            != prior_equity):
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                if (prior_marks[-1][0] != final_receipt
                        or prior_equity != next_equity):
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                retained_identities.update(mark[0] for mark in prior_marks)
                if source_receipt is None:
                    if known_source:
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                    unknown_source = True
                else:
                    _receipt(source_receipt)
                    if (unknown_source or source_receipt == next_receipt
                            or source_receipt in retained_identities
                            or next_receipt in retained_identities):
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                    known_source = True
                    retained_identities.add(source_receipt)
                retained_identities.add(next_receipt)
                historical_observations += len(prior_marks)
                # Every historic mark advances the revision once, and each
                # rollover advances it once. Reject invented/out-of-order
                # transition revisions, not just a monotonic-looking chain.
                if transition_revision != historical_observations + index:
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                chain_session, chain_opening, chain_receipt = (
                    following, next_equity, next_receipt)
                prior_revision = transition_revision
            if not transitions and any(mark[0] == chain_receipt for mark in history):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            if known_source and any(mark[0] in retained_identities for mark in history):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            # An append-only mark for a non-chain exchange session must not
            # remain invisible to integrity checks. A foreign/future mark
            # otherwise survives restart and can pollute eventual rollover.
            known_sessions = {genesis[0][1]}
            known_sessions.update(entry[2] for entry in transitions)
            if any(mark_session not in known_sessions for (mark_session,) in
                   self._db.execute(
                       "SELECT DISTINCT session_id FROM session_equity_marks")):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            if (sid != chain_session or opening != chain_opening
                    or opening_hash != chain_receipt):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            # A historic breach stays binding even after a later price
            # recovery. A manual/FATAL halt must have a non-price witness.
            halt_rows = self._db.execute(
                "SELECT session_id,reason,revision,mark_receipt "
                "FROM session_equity_halt_events ORDER BY revision").fetchall()
            # Only the active session may have a witness: rollover of ANY
            # halted session remains forbidden. At most one first LOSS and
            # one first permanent veto are possible, in that order.
            if (len(halt_rows) > 2 or bool(halt_rows) != bool(halted)
                    or any(row[0] != sid for row in halt_rows)
                    or (len(halt_rows) == 2 and (
                        halt_rows[0][1] != "LOSS"
                        or halt_rows[1][1] not in ("MANUAL", "FATAL")))):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            if prior_breach and not halted:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            active_base_revision = historical_observations + len(transitions)
            permanent_reason = None
            permanent_revision = None
            loss_revision = None
            for _, reason, event_revision, event_receipt in halt_rows:
                if (type(event_revision) is not int
                        or not active_base_revision < event_revision <= revision):
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                if reason == "LOSS":
                    if (first_breach is None or event_receipt != first_breach[0]
                            or event_revision != active_base_revision + first_breach[1]
                            or loss_revision is not None or permanent_reason is not None):
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                    loss_revision = event_revision
                elif reason in ("MANUAL", "FATAL"):
                    if (permanent_reason is not None or event_receipt is not None
                            or event_revision > active_base_revision + observations + 1
                            or (loss_revision is not None and event_revision <= loss_revision)
                            or (loss_revision is None and first_breach is not None
                                and event_revision > active_base_revision + first_breach[1])):
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                    permanent_reason, permanent_revision = reason, event_revision
                else:
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            # A permanent veto consumes one revision, irrespective of whether
            # LOSS had already latched. Mark revisions must skip precisely
            # that revision. The triggering LOSS itself consumes no extra one.
            for number, mark_revision in enumerate(active_mark_revisions, start=1):
                expected_mark_revision = active_base_revision + number
                if (permanent_revision is not None
                        and permanent_revision <= expected_mark_revision):
                    expected_mark_revision += 1
                if mark_revision != expected_mark_revision:
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            if revision != (historical_observations + observations
                            + len(transitions) + int(permanent_reason is not None)):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            return SessionEquityState(sid, opening, last, opening_hash,
                                      mark_hash, revision, observations, bool(halted),
                                      effective, policy_hash, permanent_reason,
                                      permanent_revision)
        except (sqlite3.Error, TypeError, ValueError, ArithmeticError) as exc:
            raise ValueError("SESSION_CHECKPOINT_CORRUPT") from exc

    def _immutable_history(self):
        # Match the exact permitted append, not just a coherent readback.
        version_fields = ("receipt_version,previous_close_equity,"
                          if self._rollover_schema_version() == 2 else "")
        return tuple(tuple(self._db.execute(sql).fetchall()) for sql in (
            "SELECT id,session_id,opening_equity,opening_receipt "
            "FROM session_equity_genesis ORDER BY id",
            "SELECT session_id,receipt,equity,observation_number,revision "
            "FROM session_equity_marks ORDER BY revision",
            "SELECT ordinal,previous_session,next_session,previous_mark_receipt,"
            "opening_receipt,opening_equity,revision," + version_fields +
            "opening_source_receipt FROM session_equity_rollovers ORDER BY ordinal",
            "SELECT session_id,reason,revision,mark_receipt "
            "FROM session_equity_halt_events ORDER BY revision"))

    def _require_written_state(self, expected, history):
        actual = self._read()
        if actual != expected or self._immutable_history() != history:
            raise ValueError("SESSION_CHECKPOINT_WRITE_MISMATCH")
        return actual

    def snapshot(self):
        with self._atomic(read_only=True):
            return self._read()

    def _require_owner_transaction(self):
        if not self._db.in_transaction:
            raise ValueError("SESSION_OWNER_TRANSACTION_REQUIRED")

    def _snapshot_in_transaction(self):
        """Trusted owner snapshot; no transaction-control SQL or mutation."""
        self._require_owner_transaction()
        return self._read()

    def observe(self, *, session_id, equity, receipt, expected_revision,
                reconciled=False, marks_verified=False):
        """One-way 2% halt; exact boundary counts, no recovery on price rebound.

        Verified flags must come from a trusted future integration, never UI.
        Missing/stale marks are a veto, not a fabricated zero-loss observation.
        """
        with self._atomic():
            return self._observe_mark_in_transaction(
                session_id=session_id, equity=equity, receipt=receipt,
                expected_revision=expected_revision, reconciled=reconciled,
                marks_verified=marks_verified, allow_replay=True)

    def _observe_in_transaction(self, *, session_id, equity, receipt,
                                expected_revision, reconciled=False,
                                marks_verified=False):
        """Fresh-only owner mutation; invoke via the owning financial tx.apply.

        A matching historical receipt is not a fresh CAS and must not permit
        another owner operation to commit alongside it. Recover committed
        operations through their own exact-receipt protocol instead.
        No savepoint or commit; returned state is provisional. This primitive
        does not authenticate marks or establish financial authority.
        """
        return self._observe_mark_in_transaction(
            session_id=session_id, equity=equity, receipt=receipt,
            expected_revision=expected_revision, reconciled=reconciled,
            marks_verified=marks_verified, allow_replay=False)

    def _observe_mark_in_transaction(self, *, session_id, equity, receipt,
                                     expected_revision, reconciled,
                                     marks_verified, allow_replay):
        self._require_owner_transaction()
        _session(session_id)
        _amount(equity)
        _receipt(receipt)
        if reconciled is not True or marks_verified is not True:
            raise ValueError("UNVERIFIED_SESSION_MARK")
        old = self._read()
        if old.session_id != session_id:
            raise ValueError("SESSION_MISMATCH")
        # Non-adjacent replay is idempotent, not a new observation.
        # Compare every previous receipt in this exchange session.
        prior = self._db.execute(
            "SELECT equity FROM session_equity_marks WHERE session_id=? AND receipt=?",
            (session_id, receipt)).fetchone()
        if prior is not None:
            if _amount(D(prior[0])) != equity:
                raise ValueError("CONFLICTING_SESSION_MARK_REPLAY")
            if not allow_replay:
                raise ValueError("SESSION_MARK_REPLAY_NOT_FRESH")
            return old
        if type(expected_revision) is not int or expected_revision != old.revision:
            raise ValueError("STALE_SESSION_REVISION")
        with localcontext(_CHECKPOINT_CONTEXT):
            floor = old.opening_equity * (D(1) - old.policy.daily_loss_fraction)
            halted = old.halted or equity <= floor
        genesis, marks, rollovers, halts = self._immutable_history()
        # A genesis receipt is evidence of opening, never an intraday mark.
        # In a canonical book rollover is contained, so waiting for a
        # source-aware rollover would leave this check permanently disabled.
        if not rollovers and receipt == genesis[0][3]:
            raise ValueError("SESSION_MARK_RECEIPT_REUSED")
        if any(row[-1] is not None for row in rollovers):
            retained = {genesis[0][3]}
            retained.update(row[1] for row in marks)
            for row in rollovers:
                retained.update((row[4], row[-1]))
            if receipt in retained:
                raise ValueError("SESSION_MARK_RECEIPT_REUSED")
        marks += ((session_id, receipt, str(equity), old.observations + 1,
                   old.revision + 1),)
        if halted and not old.halted:
            halts += ((session_id, "LOSS", old.revision + 1, receipt),)
        self._db.execute(
            "INSERT INTO session_equity_marks "
            "(session_id,receipt,equity,observation_number,revision) "
            "VALUES (?,?,?,?,?)",
            (session_id, receipt, str(equity), old.observations + 1,
             old.revision + 1))
        if halted and not old.halted:
            self._db.execute(
                "INSERT INTO session_equity_halt_events "
                "(session_id,reason,revision,mark_receipt) VALUES (?,?,?,?)",
                (session_id, "LOSS", old.revision + 1, receipt))
        self._db.execute("UPDATE session_equity_checkpoint SET "
                         "last_equity=?,last_mark_receipt=?,revision=?,"
                         "observations=?,halted=? WHERE id=1",
                         (str(equity), receipt, old.revision + 1,
                          old.observations + 1, int(halted)))
        return self._require_written_state(
            replace(old, last_equity=equity, last_mark_receipt=receipt,
                    revision=old.revision + 1,
                    observations=old.observations + 1, halted=halted),
            (genesis, marks, rollovers, halts))

    def rollover(self, *, previous_session, next_session, opening_equity,
                 opening_receipt, expected_revision, reconciled=False,
                 zero_pending=False, verified_calendar=False,
                 opening_source_receipt=None):
        """Durable idempotent transition, NOT integrated OMS rollover.

        The next opening equity must exactly match the previous final verified
        mark; external cash flows/corporate actions remain unsupported.
        Explicit source identity is retained for isolated synthetic evidence.
        Legacy source-less transitions cannot become source-complete or
        downgrade a source-complete chain. No old-schema migration is offered.
        This does not authenticate the source or authorize book rollover.
        """
        with self._atomic():
            return self._rollover_in_transaction(
                previous_session=previous_session, next_session=next_session,
                opening_equity=opening_equity, opening_receipt=opening_receipt,
                expected_revision=expected_revision, reconciled=reconciled,
                zero_pending=zero_pending, verified_calendar=verified_calendar,
                opening_source_receipt=opening_source_receipt)

    def _rollover_in_transaction(self, *, previous_session, next_session,
                                 opening_equity, opening_receipt,
                                 expected_revision, reconciled=False,
                                 zero_pending=False, verified_calendar=False,
                                 opening_source_receipt=None):
        """Internal owner primitive; provisional until the owner commits.

        No independent authorization or transaction control. The trusted
        owner must establish the evidence and roll back on any failure.
        All halted sessions remain ineligible for a new rollover.
        """
        self._require_owner_transaction()
        _session(previous_session)
        _session(next_session)
        _amount(opening_equity, positive=True)
        _receipt(opening_receipt)
        if opening_source_receipt is not None:
            _receipt(opening_source_receipt)
        old = self._read()
        # A real book is still pinned to one session. Neither caller
        # attestations nor a generic owner transaction can advance that
        # financial epoch yet. Catalog evidence is deliberately sufficient
        # to refuse even an apparent replay; never infer a pristine book
        # from missing metadata rows or an unfamiliar marker shape.
        # A partially restored or independently created OMS/venue store is
        # not an isolated checkpoint merely because the book tables are
        # missing. Preserve containment across all known financial catalogs,
        # including receipt/capacity-only fragments and malformed objects.
        markers = ("book_meta", "book_equity_enrollment", "buy_intents",
                   "hypothetical_fills", "hypothetical_sells",
                   "reconciliation_guard", "ledger_meta", "orders",
                   "order_events", "order_fills", "local_venue_order_v1",
                   "local_venue_fill_v1", "local_venue_lifecycle_v1",
                   "local_venue_quarantine_v1", "local_venue_config_v1",
                   "local_settlement_cursor_v1",
                   "financial_operation_receipts_v1",
                   "financial_capacity_reservations_v1")
        placeholders = ",".join("?" for _ in markers)
        from ._financial_transaction import _receipt_namespace_entries
        if _receipt_namespace_entries(self._db) or self._db.execute(
                f"SELECT 1 FROM main.sqlite_master WHERE lower(name) IN "
                f"({placeholders}) OR lower(tbl_name) IN ({placeholders}) LIMIT 1",
                markers + markers).fetchone():
            raise ValueError("BOOK_ROLLOVER_REQUIRES_COMMON_OWNER")
        if old.session_id == next_session:
            # A retry is valid only for the exact, previously committed
            # transition. Matching the active opening alone mistakenly
            # treats genesis (or a forged predecessor) as a rollover.
            prior = self._db.execute(
                "SELECT previous_session,revision,opening_source_receipt FROM session_equity_rollovers "
                "WHERE next_session=?", (next_session,)).fetchone()
            # An exact retry must carry the *original* pre-transition
            # revision and the same trusted reconciliation/calendar
            # assertions. The active checkpoint revision may have
            # advanced after the transition, so do not use it as a replay
            # token or silently treat missing assertions as verified.
            if (prior is not None and prior[0] == previous_session
                    and type(expected_revision) is int
                    and expected_revision == prior[1] - 1
                    and prior[2] == opening_source_receipt
                    and reconciled is True and zero_pending is True
                    and verified_calendar is True
                    and old.opening_equity == opening_equity
                    and old.opening_receipt == opening_receipt):
                return old
            raise ValueError("CONFLICTING_SESSION_REPLAY")
        if (old.session_id != previous_session
                or _session(next_session) <= _session(previous_session)):
            raise ValueError("SESSION_MISMATCH")
        if old.halted:
            raise ValueError("PERSISTED_SAFETY_HALT")
        if (reconciled is not True or zero_pending is not True
                or verified_calendar is not True or old.observations == 0):
            raise ValueError("ROLLOVER_NOT_VERIFIED")
        if type(expected_revision) is not int or expected_revision != old.revision:
            raise ValueError("STALE_SESSION_REVISION")
        if opening_equity != old.last_equity:
            raise ValueError("OPENING_EQUITY_MISMATCH")
        genesis, marks, rollovers, halts = self._immutable_history()
        if opening_source_receipt is not None:
            if any(row[-1] is None for row in rollovers):
                raise ValueError("ROLLOVER_SOURCE_HISTORY_UNKNOWN")
            retained = {genesis[0][3]}
            retained.update(row[1] for row in marks)
            for row in rollovers:
                retained.update((row[4], row[-1]))
            if (opening_source_receipt == opening_receipt
                    or opening_source_receipt in retained
                    or opening_receipt in retained):
                raise ValueError("ROLLOVER_SOURCE_RECEIPT_REUSED")
        elif any(row[-1] is not None for row in rollovers):
            raise ValueError("ROLLOVER_SOURCE_REQUIRED")
        version = self._rollover_schema_version()
        columns = ("ordinal,previous_session,next_session,previous_mark_receipt,"
                   "opening_receipt,opening_equity,revision,")
        values = (len(rollovers) + 1, previous_session, next_session,
                  old.last_mark_receipt, opening_receipt,
                  str(opening_equity), old.revision + 1)
        if version == 2:
            columns += "receipt_version,previous_close_equity,"
            values += (2, str(old.last_equity))
        columns += "opening_source_receipt"
        values += (opening_source_receipt,)
        rollovers += (values,)
        placeholders = ",".join("?" for _ in values)
        self._db.execute(
            "INSERT INTO session_equity_rollovers (" + columns + ") "
            "VALUES (" + placeholders + ")", values)
        self._db.execute("UPDATE session_equity_checkpoint SET "
                         "session_id=?,opening_equity=?,last_equity=?,"
                         "opening_receipt=?,last_mark_receipt=NULL,"
                         "revision=?,observations=0 WHERE id=1",
                         (next_session, str(opening_equity), str(opening_equity),
                          opening_receipt, old.revision + 1))
        return self._require_written_state(
            replace(old, session_id=next_session, opening_equity=opening_equity,
                    last_equity=opening_equity, opening_receipt=opening_receipt,
                    last_mark_receipt=None, revision=old.revision + 1,
                    observations=0),
            (genesis, marks, rollovers, halts))

    def halt(self, *, reason="MANUAL"):
        """Persist the first permanent veto; no clear method exists.

        The reason is a trusted internal classification, not external evidence.
        Existing prototype databases with the old single-row halt schema
        require a separately reviewed migration before recording LOSS->veto.
        Never silently report a successful second witness on those databases.
        """
        with self._atomic():
            return self._halt_in_transaction(reason=reason)

    def _halt_in_transaction(self, *, reason="MANUAL"):
        """Internal provisional permanent veto; trusted owner apply only.

        A first permanent veto is independent of a prior LOSS. Repeated
        permanent requests retain the first witness, not a full incident log.
        Fatal discovery outside a committed owner transaction still requires
        a durable reconciliation guard; rollback here is not acknowledgement.
        """
        self._require_owner_transaction()
        if type(reason) is not str or reason not in ("MANUAL", "FATAL"):
            raise ValueError("INVALID_PERMANENT_HALT_REASON")
        old = self._read()
        if old.permanent_veto_reason is None:
            genesis, marks, rollovers, halts = self._immutable_history()
            halts += ((old.session_id, reason, old.revision + 1, None),)
            self._db.execute(
                "INSERT INTO session_equity_halt_events "
                "(session_id,reason,revision,mark_receipt) VALUES (?,?,?,NULL)",
                (old.session_id, reason, old.revision + 1))
            self._db.execute("UPDATE session_equity_checkpoint "
                             "SET halted=1,revision=? WHERE id=1",
                             (old.revision + 1,))
            return self._require_written_state(
                replace(old, halted=True, revision=old.revision + 1,
                        permanent_veto_reason=reason,
                        permanent_veto_revision=old.revision + 1),
                (genesis, marks, rollovers, halts))
        return old
