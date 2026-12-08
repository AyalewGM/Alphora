"""Inert, transactional paper session-equity checkpoint contract (P0 #42).

Not wired to PaperSessionRunner or the OMS. Callers must first attest
reconciled book/ledger/venue state, verified and complete marks, calendar
identity and pending-order state. Synthetic receipts are not market provenance.
No public API, broker access, or unattended multi-session execution.
"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal as D, DecimalException, Inexact, localcontext
from itertools import count
import json
import re
import sqlite3

from .paper_config import PaperRiskConfig
from .risk import DAILY_LOSS_FRACTION

_RECEIPT = re.compile(r"[a-f0-9]{64}\Z")
_CENT = D("0.01")
_SAVEPOINT_SEQUENCE = count()


def _book_enrollment_present(db):
    """Treat any case-insensitive witness catalog marker as enrollment evidence.

    Only the canonical table is supported; unexpected objects or renamed
    witness layouts are integrity failures, not legacy compatibility.
    """
    rows = db.execute(
        "SELECT type,name,tbl_name FROM main.sqlite_master "
        "WHERE lower(name)='book_equity_enrollment' "
        "OR lower(tbl_name)='book_equity_enrollment'"
    ).fetchall()
    if not rows:
        return False
    if rows != [("table", "book_equity_enrollment", "book_equity_enrollment")]:
        raise ValueError("BOOK_EQUITY_ENROLLMENT_SCHEMA_INVALID")
    return True


def _book_metadata_present(db):
    """Distinguish a canonical book from a malformed case-insensitive marker.

    SQLite resolves BOOK_META as book_meta, even though catalog string
    comparisons are case-sensitive. Such a marker is not a standalone
    checkpoint database. Associated autoindexes are normal for book_meta.
    """
    rows = db.execute(
        "SELECT type,name,tbl_name FROM main.sqlite_master "
        "WHERE lower(name)='book_meta'"
    ).fetchall()
    if not rows:
        return False
    if rows != [("table", "book_meta", "book_meta")]:
        raise ValueError("BOOK_EQUITY_METADATA_SCHEMA_INVALID")
    return True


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
        with localcontext() as ctx:
            ctx.prec = 80
            ctx.traps[Inexact] = True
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
    def _atomic(self):
        # A checkpoint may share the owning book's transaction. Roll back
        # *this operation's* partial writes even if its caller catches an
        # exception and later commits unrelated book work.
        own = not self._db.in_transaction
        savepoint = None if own else f"alphora_session_checkpoint_{next(_SAVEPOINT_SEQUENCE)}"
        if own:
            self._db.execute("BEGIN IMMEDIATE")
        else:
            # Generated internally, never user-controlled SQL.
            self._db.execute(f"SAVEPOINT {savepoint}")
        try:
            self._require_local_topology()
            yield
            if own:
                self._db.execute("COMMIT")
            else:
                self._db.execute(f"RELEASE SAVEPOINT {savepoint}")
        except BaseException:
            if own:
                self._db.execute("ROLLBACK")
            else:
                self._db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                self._db.execute(f"RELEASE SAVEPOINT {savepoint}")
            raise

    def _require_local_topology(self):
        """Reject ambiguous SQL resolution before any checkpoint operation."""
        # Unqualified checkpoint SQL must never resolve to a temporary
        # shadow or an attached database if the main table is missing.
        # Inspect TEMP only when already initialized: a catalog read
        # would otherwise change the owner's connection topology.
        schemas = [row[1] for row in self._db.execute("PRAGMA database_list")]
        if any(name not in ("main", "temp") for name in schemas):
            raise ValueError("EQUITY_HISTORY_SCHEMA:ATTACHED_DATABASE")
        if "temp" in schemas and self._db.execute(
                "SELECT 1 FROM temp.sqlite_master "
                "WHERE lower(name) GLOB 'session_equity_*' "
                "OR lower(tbl_name) GLOB 'session_equity_*' "
                "OR lower(name) IN ('book_equity_enrollment','book_meta') "
                "OR lower(tbl_name) IN ('book_equity_enrollment','book_meta')"
        ).fetchone() is not None:
            raise ValueError("EQUITY_HISTORY_SCHEMA:TEMP_SHADOW")

    def _require_locally_pristine_book(self):
        """Negative evidence only: a locally unused book is not authenticated."""
        try:
            tables = ("buy_intents", "hypothetical_fills", "hypothetical_sells",
                      "reconciliation_guard")
            for table in tables:
                rows = self._db.execute(
                    "SELECT type,name,tbl_name FROM main.sqlite_master "
                    "WHERE lower(name)=?", (table,)).fetchall()
                if rows != [("table", table, table)]:
                    raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
            for table in tables[:3]:
                # Names are fixed internal constants, never caller input.
                if self._db.execute(
                        f"SELECT 1 FROM main.{table} LIMIT 1").fetchone() is not None:
                    raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
            meta_rows = self._db.execute(
                "SELECT key,value FROM main.book_meta").fetchall()
            meta = dict(meta_rows)
            # A co-located ledger can have durable order history even when
            # the reservation book itself is pristine. Missing members of a
            # detected ledger schema are ambiguous, not proof of freshness.
            ledger_tables = ("ledger_meta", "orders", "order_events", "order_fills")
            ledger_rows = {
                table: self._db.execute(
                    "SELECT type,name,tbl_name FROM main.sqlite_master "
                    "WHERE lower(name)=?", (table,)).fetchall()
                for table in ledger_tables
            }
            if any(ledger_rows.values()):
                for table in ledger_tables:
                    if ledger_rows[table] != [("table", table, table)]:
                        raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
                if self._db.execute(
                        "SELECT key,value FROM main.ledger_meta"
                ).fetchall() != [("session_id", meta.get("session_id"))]:
                    raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
                for table in ledger_tables[1:]:
                    if self._db.execute(
                            f"SELECT 1 FROM main.{table} LIMIT 1").fetchone() is not None:
                        raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
                # The supported ledger uses AUTOINCREMENT for order events.
                # Residual sequence history is additional negative evidence.
                if self._db.execute(
                        "SELECT 1 FROM main.sqlite_sequence "
                        "WHERE lower(name)='order_events' LIMIT 1"
                ).fetchone() is not None:
                    raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
            if (len(meta_rows) != 5 or set(meta) !=
                    {"session_id", "starting_cash", "cash", "halted", "risk_policy"}
                    or meta["halted"] != "0"
                    or type(meta["cash"]) is not str or len(meta["cash"]) > 64
                    or type(meta["starting_cash"]) is not str
                    or len(meta["starting_cash"]) > 64
                    or _amount(D(meta["cash"]), positive=True)
                    != _amount(D(meta["starting_cash"]), positive=True)
                    or self._db.execute("PRAGMA main.user_version").fetchone() != (1,)
                    or self._db.execute(
                        "SELECT id,state,token FROM main.reconciliation_guard"
                    ).fetchall() != [(1, "CLEAR", None)]):
                raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
        except (sqlite3.Error, DecimalException, ValueError) as exc:
            raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED") from exc

    def bootstrap(self, session_id, opening_equity, opening_receipt, *,
                  proven_new_book=False, policy=None, guarded_schema=False):
        """Only the book constructor may provide a proven fresh-book gate.

        Never call this on an old SQLite file, even if currently flat. The
        untrusted boolean is intentionally NOT a substitute for book evidence.
        """
        # Explicit fresh provisioning only: never upgrade an enrolled legacy
        # file as a side effect of opening it. This is not runtime admission.
        if type(guarded_schema) is not bool:
            raise ValueError("INVALID_CHECKPOINT_SCHEMA_SELECTION")
        _session(session_id)
        _amount(opening_equity, positive=True)
        _receipt(opening_receipt)
        # The approved $100k/2% settings remain defaults. A *new* paper
        # portfolio may request tighter limits or different starting capital;
        # neither setting can silently reconfigure an existing SQLite book.
        policy_text, policy_hash, checked = _policy_record(
            PaperRiskConfig() if policy is None else policy)
        if opening_equity != checked.starting_equity_usd:
            raise ValueError("INVALID_SESSION_STARTING_EQUITY")
        if proven_new_book is not True:
            raise ValueError("FRESH_BOOK_EVIDENCE_REQUIRED")
        with self._atomic():
            if self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='session_equity_checkpoint'").fetchone():
                raise ValueError("SESSION_CHECKPOINT_EXISTS")
            # Keep a local witness outside the checkpoint table family for
            # book-backed fixtures. It is not independent storage or a
            # trusted external enrollment, and cannot detect whole-file restore.
            if _book_enrollment_present(self._db):
                raise ValueError("BOOK_EQUITY_ENROLLMENT_EXISTS")
            book_backed = _book_metadata_present(self._db)
            if book_backed:
                self._require_locally_pristine_book()
                self._db.execute("""CREATE TABLE book_equity_enrollment (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    genesis_receipt TEXT NOT NULL, revision INTEGER NOT NULL,
                    halted INTEGER NOT NULL CHECK(halted IN (0,1))
                )""")
                self._db.execute("INSERT INTO book_equity_enrollment VALUES(1,?,0,0)",
                                 (opening_receipt,))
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
            if guarded_schema:
                # BEFORE INSERT also covers REPLACE/UPSERT regardless of
                # recursive_triggers; the active singleton is never recreated.
                self._db.execute("""CREATE TRIGGER session_equity_checkpoint_no_reinsert
                BEFORE INSERT ON session_equity_checkpoint
                WHEN EXISTS (SELECT 1 FROM session_equity_checkpoint)
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_CHECKPOINT_SINGLETON'); END""")
                self._db.execute("""CREATE TRIGGER session_equity_checkpoint_no_delete
                BEFORE DELETE ON session_equity_checkpoint
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_CHECKPOINT_SINGLETON'); END""")
                self._db.execute("""CREATE TRIGGER session_equity_checkpoint_no_unhalt
                BEFORE UPDATE OF halted ON session_equity_checkpoint
                WHEN OLD.halted=1 AND NEW.halted IS NOT 1
                BEGIN SELECT RAISE(ABORT, 'PERSISTED_SAFETY_HALT'); END""")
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
            self._db.execute("""CREATE TABLE session_equity_rollovers (
                ordinal INTEGER PRIMARY KEY CHECK(ordinal >= 1),
                previous_session TEXT NOT NULL, next_session TEXT NOT NULL UNIQUE,
                previous_mark_receipt TEXT NOT NULL, opening_receipt TEXT NOT NULL,
                opening_equity TEXT NOT NULL, revision INTEGER NOT NULL,
                opening_source_receipt TEXT
            )""")
            self._db.execute("""CREATE TRIGGER session_equity_rollovers_no_update
                BEFORE UPDATE ON session_equity_rollovers
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_ROLLOVER'); END""")
            self._db.execute("""CREATE TRIGGER session_equity_rollovers_no_delete
                BEFORE DELETE ON session_equity_rollovers
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_ROLLOVER'); END""")
            self._db.execute("INSERT INTO session_equity_genesis VALUES(1,?,?,?)",
                             (session_id, str(opening_equity), opening_receipt))
            # One-time, append-only safety halt evidence. A recovered mark
            # cannot erase an earlier loss breach; non-price/manual halts
            # require their own durable witness.
            self._db.execute("""CREATE TABLE session_equity_halt_events (
                session_id TEXT PRIMARY KEY,
                reason TEXT NOT NULL CHECK(reason IN ('LOSS','MANUAL')),
                revision INTEGER NOT NULL CHECK(revision >= 1),
                mark_receipt TEXT
            )""")
            self._db.execute("""CREATE TRIGGER session_equity_halts_no_update
                BEFORE UPDATE ON session_equity_halt_events
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_HALT'); END""")
            self._db.execute("""CREATE TRIGGER session_equity_halts_no_delete
                BEFORE DELETE ON session_equity_halt_events
                BEGIN SELECT RAISE(ABORT, 'IMMUTABLE_SESSION_HALT'); END""")
            self._db.execute("INSERT INTO session_equity_checkpoint VALUES"
                             "(1,?,?,?,?,NULL,0,0,0,?,?)",
                             (session_id, str(opening_equity), str(opening_equity),
                              opening_receipt, policy_text, policy_hash))
            state = self._read()
            self._book_enrollment(state)
            return state

    def _read(self):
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
            with localcontext() as ctx:
                ctx.prec = 80
                ctx.traps[Inexact] = True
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
            transitions = self._db.execute(
                "SELECT ordinal,previous_session,next_session,"
                "previous_mark_receipt,opening_receipt,opening_equity,revision,"
                "opening_source_receipt FROM session_equity_rollovers ORDER BY ordinal").fetchall()
            historical_observations = 0
            prior_revision = -1
            retained_identities = {chain_receipt}
            unknown_source = False
            known_source = False
            for index, (ordinal, previous, following, final_receipt,
                        next_receipt, next_equity_text, transition_revision,
                        source_receipt) in enumerate(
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
                with localcontext() as ctx:
                    ctx.prec = 80
                    ctx.traps[Inexact] = True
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
                    # Once a source-aware epoch exists, marks in that
                    # epoch cannot reuse any earlier financial identity.
                    if known_source and prior_receipt in retained_identities:
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                    prior_equity = _amount(D(prior_equity_text))
                    # No previously breached session may have rolled over.
                    if prior_equity <= previous_floor:
                        raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                if (prior_marks[-1][0] != final_receipt
                        or prior_equity != next_equity):
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
                retained_identities.update(mark[0] for mark in prior_marks)
                if source_receipt is None:
                    # Legacy synthetic transitions cannot enter a
                    # provenance-complete chain or downgrade one.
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
                "FROM session_equity_halt_events").fetchall()
            # Rollover of a halted session is forbidden. A witness from an
            # older session cannot be silently bypassed by changing the
            # checkpoint's active session ID.
            if (len(halt_rows) > 1 or bool(halt_rows) != bool(halted)
                    or (halt_rows and halt_rows[0][0] != sid)):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            if prior_breach and not halted:
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            if halt_rows:
                _, reason, event_revision, event_receipt = halt_rows[0]
                # Receipt and revision together attest the *first* loss mark.
                # A later below-floor mark cannot retroactively mint the halt;
                # nor may a prior session's revision impersonate a manual halt.
                active_base_revision = historical_observations + len(transitions)
                if (type(event_revision) is not int or event_revision < 1
                        or event_revision > revision
                        or (reason == "LOSS" and (
                            first_breach is None
                            or event_receipt != first_breach[0]
                            or event_revision != active_base_revision + first_breach[1]))
                        or (reason == "MANUAL" and (
                            event_receipt is not None
                            or not (active_base_revision + 1 <= event_revision
                                    <= active_base_revision + observations + 1)
                            # Once a loss is observed its LOSS witness already
                            # exists. A MANUAL witness must predate that mark.
                            or (first_breach is not None and
                                event_revision > active_base_revision
                                + first_breach[1])))
                        or reason not in ("LOSS", "MANUAL")):
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            # A valid revision is exactly the number of immutable mutations:
            # all observed marks, all rollovers, plus one optional manual
            # halt. A LOSS halt is part of its triggering mark, not an
            # additional revision. Otherwise corrupt revision bumps can
            # spoof optimistic concurrency or replay state after restart.
            manual_halts = int(bool(halt_rows) and halt_rows[0][1] == "MANUAL")
            # Each immutable mark is bound to its global revision. A MANUAL
            # halt consumes one separate revision; marks before it have no
            # gap, while marks after it must have exactly one. This rejects
            # a backdated halt witness even if its local trigger was removed.
            manual_revision = halt_rows[0][2] if manual_halts else None
            active_base_revision = historical_observations + len(transitions)
            for number, mark_revision in enumerate(active_mark_revisions, start=1):
                expected_mark_revision = active_base_revision + number
                if (manual_revision is not None
                        and manual_revision <= expected_mark_revision):
                    expected_mark_revision += 1
                if mark_revision != expected_mark_revision:
                    raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            if revision != (historical_observations + observations
                            + len(transitions) + manual_halts):
                raise ValueError("SESSION_CHECKPOINT_CORRUPT")
            return SessionEquityState(sid, opening, last, opening_hash,
                                      mark_hash, revision, observations, bool(halted),
                                      effective, policy_hash)
        except (sqlite3.Error, TypeError, ValueError, ArithmeticError) as exc:
            raise ValueError("SESSION_CHECKPOINT_CORRUPT") from exc

    def _immutable_history(self):
        # Compare the exact permitted append set as well as the reconstructed
        # state. A structurally valid history can still contain an altered
        # non-final mark that does not change the current state or halt.
        return tuple(tuple(self._db.execute(sql).fetchall()) for sql in (
            "SELECT id,session_id,opening_equity,opening_receipt "
            "FROM session_equity_genesis ORDER BY id",
            "SELECT session_id,receipt,equity,observation_number,revision "
            "FROM session_equity_marks ORDER BY revision",
            "SELECT ordinal,previous_session,next_session,previous_mark_receipt,"
            "opening_receipt,opening_equity,revision,opening_source_receipt "
            "FROM session_equity_rollovers ORDER BY ordinal",
            "SELECT session_id,reason,revision,mark_receipt "
            "FROM session_equity_halt_events ORDER BY session_id"))

    def _book_enrollment(self, state):
        """Validate the local witness before observing or mutating a book-backed checkpoint."""
        book_backed = _book_metadata_present(self._db)
        if not _book_enrollment_present(self._db):
            if book_backed:
                raise ValueError("BOOK_EQUITY_ENROLLMENT_MISSING")
            return False
        if not book_backed:
            raise ValueError("BOOK_EQUITY_METADATA_SCHEMA_INVALID")
        genesis = self._db.execute(
            "SELECT opening_receipt FROM main.session_equity_genesis WHERE id=1"
        ).fetchone()
        witness = self._db.execute(
            "SELECT id,genesis_receipt,revision,halted FROM main.book_equity_enrollment"
        ).fetchall()
        if genesis is None or witness != [(1, genesis[0], state.revision, int(state.halted))]:
            raise ValueError("BOOK_EQUITY_ENROLLMENT_MISMATCH")
        # The present reservation book is single-session: the checkpoint
        # may not enroll or advance independently of its pinned identity.
        # Matching a local witness is not independent proof of enrollment.
        rows = self._db.execute(
            "SELECT key,value FROM main.book_meta "
            "WHERE key IN ('session_id','starting_cash','risk_policy')"
        ).fetchall()
        meta = dict(rows)
        try:
            cash = meta.get("starting_cash")
            if type(cash) is not str or len(cash) > 64:
                raise ValueError("INVALID_SESSION_EQUITY")
            opening = _amount(D(cash), positive=True)
        except (DecimalException, ValueError) as exc:
            raise ValueError("BOOK_EQUITY_SESSION_POLICY_MISMATCH") from exc
        if (len(rows) != 3 or len(meta) != 3
                or meta.get("session_id") != state.session_id
                or opening != state.opening_equity
                or opening != state.policy.starting_equity_usd
                or meta.get("risk_policy") != state.policy.risk_policy().fingerprint()):
            raise ValueError("BOOK_EQUITY_SESSION_POLICY_MISMATCH")
        return True

    def _require_written_state(self, expected, history, *, book_enrolled=False):
        # A syntactically valid old checkpoint is not acknowledgement of a
        # requested transition: SQLite triggers can silently ignore writes.
        actual = self._read()
        if actual != expected or self._immutable_history() != history:
            raise ValueError("SESSION_CHECKPOINT_WRITE_MISMATCH")
        if book_enrolled:
            self._db.execute(
                "UPDATE main.book_equity_enrollment SET revision=?,halted=? "
                "WHERE id=1 AND revision=? AND halted<=?",
                (actual.revision, int(actual.halted), actual.revision - 1,
                 int(actual.halted)))
            if not self._book_enrollment(actual):
                raise ValueError("BOOK_EQUITY_ENROLLMENT_MISSING")
            if self._read() != expected or self._immutable_history() != history:
                raise ValueError("SESSION_CHECKPOINT_WRITE_MISMATCH")
        return actual

    def snapshot(self):
        """Read locally consistent state, never independently authenticated authority.

        A missing or inconsistent book witness is an integrity failure, not
        an unhalted view. An outer transaction still describes tentative state.
        """
        with self._atomic():
            state = self._read()
            self._book_enrollment(state)
            return state

    def observe(self, *, session_id, equity, receipt, expected_revision,
                reconciled=False, marks_verified=False):
        """One-way 2% halt; exact boundary counts, no recovery on price rebound.

        Verified flags must come from a trusted future integration, never UI.
        Missing/stale marks are a veto, not a fabricated zero-loss observation.
        """
        _session(session_id)
        _amount(equity)
        _receipt(receipt)
        if reconciled is not True or marks_verified is not True:
            raise ValueError("UNVERIFIED_SESSION_MARK")
        with self._atomic():
            return self._observe_locked(session_id=session_id, equity=equity,
                                        receipt=receipt, expected_revision=expected_revision)

    def _observe_locked(self, *, session_id, equity, receipt, expected_revision):
        """Internal noncommitting step; caller owns validation and rollback.

        Not an admission API. Only use under a serialized transaction owner
        that rolls back the entire transaction on failure and independently
        verifies reconciliation and mark provenance. Recheck scalar inputs
        here, including on the replay path; do not rely on public wrappers.
        """
        if not self._db.in_transaction:
            raise ValueError("SESSION_CHECKPOINT_TRANSACTION_REQUIRED")
        self._require_local_topology()
        _session(session_id)
        _amount(equity)
        _receipt(receipt)
        old = self._read()
        book_enrolled = self._book_enrollment(old)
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
            return old
        if type(expected_revision) is not int or expected_revision != old.revision:
            raise ValueError("STALE_SESSION_REVISION")
        with localcontext() as ctx:
            ctx.prec = 80
            ctx.traps[Inexact] = True
            floor = old.opening_equity * (D(1) - old.policy.daily_loss_fraction)
            halted = old.halted or equity <= floor
        genesis, marks, rollovers, halts = self._immutable_history()
        # Legacy synthetic histories retain their original replay contract.
        # Once a source-aware rollover exists, every new mark must be
        # distinct from retained boundary and prior-session identities.
        # The exact active-session retry above remains a no-op.
        if any(row[-1] is not None for row in rollovers):
            retained = {genesis[0][3]}
            retained.update(row[1] for row in marks if row[0] != session_id)
            for row in rollovers:
                retained.update((row[4], row[-1]))
            if receipt in retained:
                raise ValueError("HISTORICAL_SESSION_MARK_RECEIPT")
        mark = (session_id, receipt, str(equity), old.observations + 1,
                old.revision + 1)
        marks += (mark,)
        self._db.execute(
            "INSERT INTO session_equity_marks "
            "(session_id,receipt,equity,observation_number,revision) "
            "VALUES (?,?,?,?,?)",
            (session_id, receipt, str(equity), old.observations + 1,
             old.revision + 1))
        if halted and not old.halted:
            halts += ((session_id, "LOSS", old.revision + 1, receipt),)
            self._db.execute(
                "INSERT INTO session_equity_halt_events "
                "(session_id,reason,revision,mark_receipt) VALUES (?,?,?,?)",
                (session_id, "LOSS", old.revision + 1, receipt))
        self._db.execute("UPDATE session_equity_checkpoint SET "
                         "last_equity=?,last_mark_receipt=?,revision=?,"
                         "observations=?,halted=? WHERE id=1",
                         (str(equity), receipt, old.revision + 1,
                          old.observations + 1, int(halted)))
        return self._require_written_state(replace(
            old, last_equity=equity, last_mark_receipt=receipt,
            revision=old.revision + 1, observations=old.observations + 1,
            halted=halted), (genesis, marks, rollovers, halts),
            book_enrolled=book_enrolled)

    def rollover(self, *, previous_session, next_session, opening_equity,
                 opening_receipt, expected_revision, reconciled=False,
                 zero_pending=False, verified_calendar=False,
                 opening_source_receipt=None):
        """Durable idempotent transition, NOT integrated OMS rollover.

        The next opening equity must exactly match the previous final verified
        mark; external cash flows/corporate actions remain unsupported.
        Explicit source identity enables the draft provenance-aware path.
        Legacy synthetic calls remain inert; unknown historical sources
        cannot be promoted into a provenance-complete chain. No migration
        or operational activation is supplied by this checkpoint.
        """
        _session(previous_session)
        _session(next_session)
        _amount(opening_equity, positive=True)
        _receipt(opening_receipt)
        if opening_source_receipt is not None:
            _receipt(opening_source_receipt)
        with self._atomic():
            old = self._read()
            book_enrolled = self._book_enrollment(old)
            # A checkpoint-only transition would advance the durable risk
            # epoch while the single-session book, ledger and venue remain
            # pinned to the predecessor. Caller booleans cannot establish
            # common ownership or verified settlement. Until the integrated
            # owner exists, even an apparent replay cannot authorize this.
            if book_enrolled:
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
            rollovers += ((len(rollovers) + 1, previous_session, next_session,
                           old.last_mark_receipt, opening_receipt,
                           str(opening_equity), old.revision + 1, opening_source_receipt),)
            self._db.execute(
                "INSERT INTO session_equity_rollovers "
                "(ordinal,previous_session,next_session,previous_mark_receipt,"
                "opening_receipt,opening_equity,revision,opening_source_receipt) "
                "VALUES ((SELECT COALESCE(MAX(ordinal),0)+1 FROM "
                "session_equity_rollovers),?,?,?,?,?,?,?)",
                (previous_session, next_session, old.last_mark_receipt,
                 opening_receipt, str(opening_equity), old.revision + 1,
                 opening_source_receipt))
            self._db.execute("UPDATE session_equity_checkpoint SET "
                             "session_id=?,opening_equity=?,last_equity=?,"
                             "opening_receipt=?,last_mark_receipt=NULL,"
                             "revision=?,observations=0 WHERE id=1",
                             (next_session, str(opening_equity), str(opening_equity),
                              opening_receipt, old.revision + 1))
            return self._require_written_state(replace(
                old, session_id=next_session, opening_equity=opening_equity,
                last_equity=opening_equity, opening_receipt=opening_receipt,
                last_mark_receipt=None, revision=old.revision + 1,
                observations=0), (genesis, marks, rollovers, halts),
                book_enrolled=book_enrolled)

    def halt(self):
        """Manual/FATAL permanent veto; no clear method exists."""
        with self._atomic():
            return self._halt_locked()

    def _halt_locked(self):
        """Internal noncommitting halt; caller must roll back on any failure."""
        if not self._db.in_transaction:
            raise ValueError("SESSION_CHECKPOINT_TRANSACTION_REQUIRED")
        self._require_local_topology()
        old = self._read()
        book_enrolled = self._book_enrollment(old)
        if not old.halted:
            genesis, marks, rollovers, halts = self._immutable_history()
            halts += ((old.session_id, "MANUAL", old.revision + 1, None),)
            self._db.execute(
                "INSERT INTO session_equity_halt_events "
                "(session_id,reason,revision,mark_receipt) VALUES (?,?,?,NULL)",
                (old.session_id, "MANUAL", old.revision + 1))
            self._db.execute("UPDATE session_equity_checkpoint "
                             "SET halted=1,revision=? WHERE id=1",
                             (old.revision + 1,))
            return self._require_written_state(replace(
                old, halted=True, revision=old.revision + 1),
                (genesis, marks, rollovers, halts),
            book_enrolled=book_enrolled)
        return old
