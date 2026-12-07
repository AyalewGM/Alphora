"""Bounded local replay research store, deliberately NOT a BrokerAdapter.

Reuses the offline simulator; never use these local receipts as an independent
authority or to release OMS reservations. No runtime wiring, remote I/O,
market-data source, risk authorization, partial fills or rollover. A coordinated
restore of the store and its metadata is not detectable here.
"""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import (Context, Decimal as D, DivisionByZero, InvalidOperation,
                     Overflow, ROUND_HALF_EVEN, localcontext)
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from .base import DispatchRequest
from .paper import PaperBrokerAdapter

_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_MONEY = re.compile(r"[0-9]{1,16}(?:\.[0-9]{1,8})?\Z")
MAX_EVENTS = 256
# Separate bounded local archive; no indefinite-operation guarantee.
MAX_ARCHIVED_HISTORY = 1024
MAX_COMMAND = 4096
MAX_RECEIPT = 65536


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False, default=str)


def _history_digest(*parts):
    # Local corruption detection only. The database owner can rewrite the
    # entire chain and anchor; this is not an authenticated authority.
    return sha256(_encode(list(parts)).encode("ascii")).hexdigest()


def _ident(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("INVALID_REPLAY_ID")
    return value


def _decimal(value):
    if not isinstance(value, str) or not _MONEY.fullmatch(value):
        raise ValueError("INVALID_REPLAY_DECIMAL")
    return D(value)


def _utc(value):
    if not isinstance(value, str) or len(value) > 32:
        raise ValueError("INVALID_REPLAY_TIME")
    at = datetime.fromisoformat(value)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("INVALID_REPLAY_TIME")
    at = at.astimezone(timezone.utc)
    if at.isoformat() != value:
        raise ValueError("NONCANONICAL_REPLAY_TIME")
    return at


def _replay_context():
    # Do not inherit either the caller context or mutable DefaultContext.
    # Intentional price rounding remains permitted; the venue retains its
    # stricter exact accounting checks inside this deterministic boundary.
    return Context(prec=50, rounding=ROUND_HALF_EVEN, Emin=-999999,
                   Emax=999999, capitals=1, clamp=0, flags=[],
                   traps=[InvalidOperation, DivisionByZero, Overflow])


def _apply(venue, command):
    with localcontext(_replay_context()):
        return _apply_pinned(venue, command)


def _apply_pinned(venue, command):
    if type(command) is not list or not command:
        raise ValueError("INVALID_REPLAY_COMMAND")
    if command[0] == "dispatch" and len(command) == 6:
        _, client, symbol, side, qty, price = command
        return asdict(venue.dispatch(
            DispatchRequest(symbol, side, qty, _decimal(price)),
            client_order_id=_ident(client)))
    if command[0] == "cancel" and len(command) == 2:
        return asdict(venue.cancel(_ident(command[1])))
    if command[0] == "advance" and len(command) == 3:
        marks = command[1]
        if type(marks) is not dict or len(marks) > 32:
            raise ValueError("INVALID_REPLAY_MARKS")
        return [asdict(event) for event in venue.advance(
            {symbol: _decimal(price) for symbol, price in marks.items()},
            at=_utc(command[2]))]
    raise ValueError("INVALID_REPLAY_COMMAND")


class BoundedLocalReplay:
    """One explicitly enrolled local account/generation, bounded replay only.

    Every working simulated order reserves one future event slot for cancel.
    At capacity, exact operation retries still return their original receipt.
    Optional explicitly enrolled segment seals are committed atomically with
    the boundary event. Full replay and the global event cap remain unchanged;
    no segment compaction or independently authenticated seal. An opt-in
    fixture can record an explicit capacity increase within MAX_EVENTS;
    the original enrollment and historical event digests are never rewritten.
    The cap bounds retained logical rows and their encoded payload, not disk
    allocation, SQLite WAL size, or elapsed time. Never evict a receipt.
    Optional enrolled BUY admission budgets one liquidation attempt per
    potential holding; it does not reserve disk space or prevent exhaustion
    by unrelated events, failed exits, or repeated partial liquidation.
    The opt-in local sealed archive separates active capacity from a bounded
    full history; it still replays all rows and does not authenticate storage.
    """

    def __init__(self, path, *, account, generation, max_events=MAX_EVENTS,
                 starting_cash="100000.00", fee="0.00", slippage_bps="0",
                 segment_events=None, reserve_exit_capacity=False,
                 capacity_transitions=False, guarded_authority=None,
                 archive_sealed_fixture=False, reserve_archive_exit_fixture=False,
                 reserve_one_replacement_fixture=False,
                 allow_repeat_replacement_fixture=False,
                 preserve_idle_mark_exit_fixture=False,
                 preserve_working_buy_mark_exit_fixture=False,
                 preserve_working_sell_mark_exit_fixture=False):
        self.path = Path(path).resolve()
        if type(max_events) is not int or not 1 <= max_events <= MAX_EVENTS:
            raise ValueError("INVALID_REPLAY_CAP")
        self._cap = max_events
        if segment_events is not None and (type(segment_events) is not int
                or not 1 <= segment_events <= max_events):
            raise ValueError("INVALID_REPLAY_SEGMENT_SIZE")
        self._segment_events = segment_events
        if type(reserve_exit_capacity) is not bool:
            raise ValueError("INVALID_REPLAY_EXIT_CAPACITY_POLICY")
        self._reserve_exit_capacity = reserve_exit_capacity
        if (type(preserve_idle_mark_exit_fixture) is not bool or
                (preserve_idle_mark_exit_fixture and not reserve_exit_capacity)):
            raise ValueError("INVALID_REPLAY_IDLE_MARK_EXIT_POLICY")
        self._preserve_idle_mark_exit = preserve_idle_mark_exit_fixture
        if (type(preserve_working_buy_mark_exit_fixture) is not bool or
                (preserve_working_buy_mark_exit_fixture and not self._preserve_idle_mark_exit)):
            raise ValueError("INVALID_REPLAY_WORKING_BUY_MARK_EXIT_POLICY")
        self._preserve_working_buy_mark_exit = preserve_working_buy_mark_exit_fixture
        if (type(preserve_working_sell_mark_exit_fixture) is not bool or
                (preserve_working_sell_mark_exit_fixture and
                 (not self._preserve_working_buy_mark_exit or archive_sealed_fixture))):
            raise ValueError("INVALID_REPLAY_WORKING_SELL_MARK_EXIT_POLICY")
        self._preserve_working_sell_mark_exit = preserve_working_sell_mark_exit_fixture
        if type(capacity_transitions) is not bool:
            raise ValueError("INVALID_REPLAY_TRANSITION_POLICY")
        self._capacity_transitions = capacity_transitions
        if guarded_authority is not None and (type(guarded_authority) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", guarded_authority)):
            raise ValueError("INVALID_REPLAY_GUARDED_AUTHORITY")
        self._guarded_authority = guarded_authority
        if (type(archive_sealed_fixture) is not bool or
                (archive_sealed_fixture and (guarded_authority is None or
                 segment_events is None or capacity_transitions))):
            raise ValueError("INVALID_REPLAY_ARCHIVE_POLICY")
        self._archive_sealed = archive_sealed_fixture
        if (type(reserve_archive_exit_fixture) is not bool or
                (reserve_archive_exit_fixture and not archive_sealed_fixture)):
            raise ValueError("INVALID_REPLAY_ARCHIVE_EXIT_POLICY")
        self._reserve_archive_exit = reserve_archive_exit_fixture
        if (type(reserve_one_replacement_fixture) is not bool or
                (reserve_one_replacement_fixture and not self._reserve_archive_exit)):
            raise ValueError("INVALID_REPLAY_REPLACEMENT_POLICY")
        self._reserve_one_replacement = reserve_one_replacement_fixture
        # A distinct enrollment allows repricing only from spare history;
        # it never spends the terminal full-fill budget or migrates old rows.
        if (type(allow_repeat_replacement_fixture) is not bool or
                (allow_repeat_replacement_fixture and
                 (not self._reserve_archive_exit or self._reserve_one_replacement))):
            raise ValueError("INVALID_REPLAY_REPEAT_REPLACEMENT_POLICY")
        self._allow_repeat_replacement = allow_repeat_replacement_fixture
        self._cash = _decimal(starting_cash)
        self._fee = _decimal(fee)
        self._slippage = _decimal(slippage_bps)
        self._enrollment = _encode(["alphora-local-replay-v2", _ident(account),
                                    _ident(generation), max_events,
                                    starting_cash, fee, slippage_bps])
        if segment_events is not None:
            self._enrollment = _encode(["alphora-sealed-fixture-v1",
                                        self._enrollment, segment_events])
        if reserve_exit_capacity:
            self._enrollment = _encode(["alphora-buy-capacity-fixture-v1",
                                        self._enrollment])
        if self._preserve_idle_mark_exit:
            self._enrollment = _encode(["alphora-idle-mark-exit-fixture-v1",
                                        self._enrollment])
        if self._preserve_working_buy_mark_exit:
            self._enrollment = _encode(["alphora-working-buy-mark-exit-fixture-v1",
                                        self._enrollment])
        if self._preserve_working_sell_mark_exit:
            self._enrollment = _encode(["alphora-working-sell-mark-exit-fixture-v1",
                                        self._enrollment])
        if capacity_transitions:
            self._enrollment = _encode(["alphora-capacity-transition-fixture-v1",
                                        self._enrollment])
        if guarded_authority is not None:
            self._enrollment = _encode(["alphora-guarded-replay-fixture-v1",
                                        self._enrollment, guarded_authority])
        if self._archive_sealed:
            self._enrollment = _encode(["alphora-local-sealed-archive-v1",
                                        self._enrollment, MAX_ARCHIVED_HISTORY])
        if self._reserve_archive_exit:
            self._enrollment = _encode(["alphora-archive-exit-budget-v1",
                                        self._enrollment])
        if self._reserve_one_replacement:
            self._enrollment = _encode(["alphora-one-replacement-fixture-v1",
                                        self._enrollment])
        if self._allow_repeat_replacement:
            self._enrollment = _encode(["alphora-repeat-replacement-fixture-v1",
                                        self._enrollment])
        self._genesis = _history_digest("alphora-replay-genesis-v2", self._enrollment)
        self._new_venue()  # validate config even for empty history

    def _risk_enrollment_digest(self):
        """Stable content commitment to the exact enrolled replay config.

        The financial owner must verify persisted enrollment under its
        writer lock before use. This is not authenticated authority,
        a mutable history anchor, or an admission grant.
        """
        return _history_digest("alphora-paper-risk-replay-enrollment-v1",
                               self._enrollment)

    def _new_venue(self):
        with localcontext(_replay_context()):
            return PaperBrokerAdapter(starting_cash=self._cash,
                                      fee_per_order=self._fee,
                                      slippage_bps=self._slippage)

    @contextmanager
    def _transaction(self):
        # mode=rw prevents accidental fresh databases on restart.
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True,
                             isolation_level=None, timeout=10)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def enroll_new(self):
        """Explicit exclusive creation; never overwrite or repair a store.

        Failed initialization leaves a file that must be investigated, not
        silently re-enrolled. Callers must retain enrollment independently.
        """
        with self.path.open("xb"):
            pass
        with self._transaction() as db:
            self._enroll_locked(db)

    def _require_transaction_binding(self, db):
        # Misuse check only: an active transaction and matching main filename
        # do not prove owner identity, a write lock or a guarded capability.
        main = [filename for _, name, filename in db.execute("PRAGMA database_list")
                if name == "main"]
        if (not db.in_transaction or len(main) != 1 or not main[0]
                or Path(main[0]).resolve() != self.path):
            raise ValueError("REPLAY_TRANSACTION_BINDING_REQUIRED")

    def _enroll_locked(self, db):
        """Create replay schema inside an existing fixture-owned transaction.

        Private integration seam; not permission to enroll an existing runtime
        account. The owner must prove fresh storage and pin the enrollment.
        """
        self._require_transaction_binding(db)
        db.execute("CREATE TABLE enrollment (id INTEGER PRIMARY KEY "
                   "CHECK(id=1), config TEXT NOT NULL, n INTEGER NOT NULL, "
                   "anchor TEXT NOT NULL)")
        db.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, "
                   "operation TEXT UNIQUE NOT NULL, command TEXT NOT NULL, "
                   "receipt TEXT NOT NULL, digest TEXT NOT NULL)")
        if self._archive_sealed:
            db.execute("CREATE TABLE archive_events (seq INTEGER PRIMARY KEY, "
                       "operation TEXT UNIQUE NOT NULL, command TEXT NOT NULL, "
                       "receipt TEXT NOT NULL, digest TEXT NOT NULL)")
        if self._segment_events is not None:
            db.execute("CREATE TABLE segment_seals (segment INTEGER PRIMARY KEY, "
                       "end_seq INTEGER UNIQUE NOT NULL, anchor TEXT NOT NULL, "
                       "state_digest TEXT NOT NULL)")
        db.execute("INSERT INTO enrollment VALUES (1, ?, 0, ?)",
                   (self._enrollment, self._genesis))
        _, n, anchor, cap = self._rebuild_with_capacity(db)
        if (n, anchor, cap) != (0, self._genesis, self._cap):
            raise ValueError("REPLAY_ENROLLMENT_WRITE_MISMATCH")

    def _segment_seal(self, venue, seq, anchor):
        # Import lazily: the witness itself uses this module\'s encoder.
        from .replay_state_witness import replay_state_witness
        with localcontext(_replay_context()):
            state_digest = _history_digest("alphora-segment-state-v1",
                                           self._enrollment, seq, anchor,
                                           replay_state_witness(venue))
        return (seq // self._segment_events, seq, anchor, state_digest)

    def _check_buy_capacity(self, venue, command, retained_events, cap):
        # This opt-in fixture gate protects BUY admission only. Never use
        # the conservative plan to veto SELL or cancellation. Other events
        # can still exhaust storage; it is not an operational exit guarantee.
        if not self._reserve_exit_capacity or command[:1] != ["dispatch"] or command[3] != "BUY":
            return
        from .replay_capacity import plan_segment_capacity
        with localcontext(_replay_context()):
            plan = plan_segment_capacity(
                retained_events=retained_events, event_capacity=cap,
                held_symbols=tuple(p.symbol for p in venue.positions()),
                working_orders=tuple((o.side, o.symbol) for o in venue.open_orders()))
        if not plan.projected_discretionary_state_fits:
            raise ValueError("REPLAY_BUY_EXIT_CAPACITY")

    def _check_idle_mark_capacity(self, venue, command, value, retained_events, cap):
        """Protect a finite liquidation budget from discretionary no-fill marks.

        Separate enrollments extend idle-only protection to working BUYs
        and SELL-only books with a quantity-aware residual liquidation budget.
        Never veto a fill or cancellation here. Failed exits, partial exits
        and physical storage are outside this fixture's guarantee.
        """
        if (not self._preserve_idle_mark_exit or command[:1] != ["advance"]
                or value != []):
            return
        orders = tuple((o.side, o.symbol) for o in venue.open_orders())
        if orders and not any(side == "BUY" for side, _ in orders):
            if self._preserve_working_sell_mark_exit:
                # Working SELLs already own one terminal slot each. Only
                # residual shares need an additional dispatch and fill.
                if retained_events + self._full_fill_exit_slots(venue) > cap:
                    raise ValueError("REPLAY_WORKING_SELL_MARK_EXIT_CAPACITY")
            return
        if orders and not self._preserve_working_buy_mark_exit:
            return
        from .replay_capacity import plan_segment_capacity
        with localcontext(_replay_context()):
            plan = plan_segment_capacity(
                retained_events=retained_events, event_capacity=cap,
                held_symbols=tuple(p.symbol for p in venue.positions()),
                working_orders=orders)
        if not plan.projected_discretionary_state_fits:
            raise ValueError("REPLAY_WORKING_BUY_MARK_EXIT_CAPACITY" if orders else
                             "REPLAY_IDLE_MARK_EXIT_CAPACITY")

    @staticmethod
    def _full_fill_exit_slots(venue):
        """Count terminal slots plus residual liquidation attempts.

        Each working order gets one terminal event. For every possible long
        quantity not covered by working SELLs, allow another dispatch + fill.
        Pending BUY quantity is included even if it has not settled. Existing
        whole-fill simulator semantics only; marketability, physical storage,
        and repeated cancelled/failed exits are not guaranteed.
        """
        possible = {p.symbol: p.qty for p in venue.positions()}
        orders = venue.open_orders()
        for order in orders:
            remaining = order.qty - order.filled
            if order.side == "BUY":
                possible[order.symbol] = possible.get(order.symbol, 0) + remaining
            else:
                possible[order.symbol] = possible.get(order.symbol, 0) - remaining
        return len(orders) + 2 * sum(qty > 0 for qty in possible.values())

    def _archive_exit_fits(self, venue, seq, replacement_used=False):
        if not self._reserve_archive_exit:
            return True
        required = self._full_fill_exit_slots(venue)
        orders = venue.open_orders()
        # Legacy enrollment reserves one replacement for the generation.
        # Repeat enrollment instead uses only surplus above terminal budget.
        if self._reserve_one_replacement and not replacement_used and (orders or required):
            required += 1
        return seq + required <= MAX_ARCHIVED_HISTORY

    def _apply_enrolled_command(self, venue, command, replacement_used):
        if type(command) is not list or command[:1] != ["replace_sell_v1"]:
            return _apply(venue, command), replacement_used
        if (len(command) != 4 or not (self._allow_repeat_replacement or
                (self._reserve_one_replacement and not replacement_used))):
            raise ValueError("REPLAY_REPLACEMENT_NOT_AVAILABLE")
        _, old_id, new_client, price = command
        with localcontext(_replay_context()):
            old = venue.order_status(_ident(old_id))
            new_client = _ident(new_client)
            limit = _decimal(price)
            if (old is None or old.side != "SELL" or old.status != "ACCEPTED"
                    or old.filled != 0 or new_client == old.client_order_id
                    or venue.order_by_client(new_client) is not None):
                raise ValueError("INVALID_REPLAY_REPLACEMENT")
            # Both operations affect only the detached reconstructed venue.
            # A failed dispatch discards the cancellation; no SQL event is written.
            cancelled = venue.cancel(old.broker_order_id)
            if cancelled.status != "CANCELLED":
                raise ValueError("REPLAY_REPLACEMENT_CANCEL_FAILED")
            ack = venue.dispatch(DispatchRequest(old.symbol, "SELL", old.qty, limit),
                                 client_order_id=new_client)
            if not ack.accepted or ack.reason != "ACCEPTED":
                raise ValueError("REPLAY_REPLACEMENT_DISPATCH_FAILED")
            return {"cancel": asdict(cancelled), "dispatch": asdict(ack)}, True

    def _transition(self, command, cap, predecessor, seq):
        # Caller pin and hash chain are only local fixture evidence. They do
        # not establish independent authority, freshness or recovery rights.
        if not self._capacity_transitions:
            raise ValueError("REPLAY_TRANSITIONS_DISABLED")
        if type(command) is not list or len(command) != 4:
            raise ValueError("INVALID_REPLAY_TRANSITION")
        _, old, new, anchor = command
        if (type(old) is not int or type(new) is not int
                or not 1 <= old < new <= MAX_EVENTS):
            raise ValueError("INVALID_REPLAY_TRANSITION")
        if old != cap or anchor != predecessor:
            raise ValueError("REPLAY_TRANSITION_PREDECESSOR")
        return new, {"old_capacity": old, "new_capacity": new,
                     "predecessor": anchor, "sequence": seq}

    def _rebuild(self, db):
        venue, n, anchor, _ = self._rebuild_with_capacity(db)
        return venue, n, anchor

    def _history_table(self):
        # Fixed SQL literals. Local archive is not independently authenticated.
        if self._archive_sealed:
            return ("(SELECT *, 0 AS archived FROM events UNION ALL "
                    "SELECT *, 1 AS archived FROM archive_events)")
        return "(SELECT *, 0 AS archived FROM events)"

    def _active_count_at_event(self, seq):
        # Check capacity BEFORE the completed segment is moved.
        return ((seq - 1) % self._segment_events + 1
                if self._archive_sealed else seq)

    def _rebuild_with_capacity(self, db, *, include_replacement=False):
        cap = self._cap
        bound = (MAX_ARCHIVED_HISTORY if self._archive_sealed else
                 MAX_EVENTS if self._capacity_transitions else cap)
        meta = db.execute("SELECT config, n FROM enrollment WHERE id=1").fetchone()
        if (meta is None or meta[0] != self._enrollment
                or type(meta[1]) is not int or not 0 <= meta[1] <= bound):
            raise ValueError("REPLAY_ENROLLMENT_MISMATCH")
        n = meta[1]
        # v1 stores have incompatible enrollment and must not be migrated
        # automatically or silently enrolled as new accounts.
        anchor = db.execute("SELECT anchor FROM enrollment WHERE id=1 "
                            "AND length(CAST(anchor AS BLOB))=64").fetchone()
        if anchor is None:
            raise ValueError("REPLAY_HISTORY_ANCHOR")
        predecessor = self._genesis
        # Inspect bounded lengths before materializing stored payloads.
        rows = db.execute(
            "SELECT seq, length(CAST(operation AS BLOB)), "
             "length(CAST(command AS BLOB)), length(CAST(receipt AS BLOB)), "
            "length(CAST(digest AS BLOB)), archived "
            "FROM " + self._history_table() + " ORDER BY seq LIMIT ?",
            (bound + 1,)).fetchall()
        if len(rows) != n:
            raise ValueError("REPLAY_HISTORY_COUNT")
        seals = []
        if self._segment_events is not None:
            # Keep all historical operation IDs and receipts. Seals validate
            # boundaries, not compacted restoration or extra total capacity.
            seal_count = n // self._segment_events
            sizes = db.execute("SELECT length(CAST(anchor AS BLOB)), "
                               "length(CAST(state_digest AS BLOB)) "
                               "FROM segment_seals ORDER BY segment LIMIT ?",
                               (seal_count + 1,)).fetchall()
            if len(sizes) != seal_count or any(row != (64, 64) for row in sizes):
                raise ValueError("REPLAY_SEGMENT_SEAL_BOUNDS")
            seals = db.execute("SELECT segment, end_seq, anchor, state_digest "
                               "FROM segment_seals ORDER BY segment LIMIT ?",
                               (seal_count + 1,)).fetchall()
        venue = self._new_venue()
        seen = set()
        replacement_used = False
        archived_through = (n - n % self._segment_events
                            if self._archive_sealed else 0)
        for expected, row in enumerate(rows, 1):
            seq, key_len, command_len, receipt_len, digest_len, archived = row
            if archived != int(seq <= archived_through):
                raise ValueError("REPLAY_ARCHIVE_PLACEMENT")
            if (seq != expected or not 1 <= key_len <= 128
                    or not 1 <= command_len <= MAX_COMMAND
                    or not 1 <= receipt_len <= MAX_RECEIPT or digest_len != 64):
                raise ValueError("REPLAY_HISTORY_BOUNDS")
            table = "archive_events" if archived else "events"
            key, raw, receipt, digest = db.execute(
                "SELECT operation, command, receipt, digest FROM " + table + " WHERE seq=?",
                (seq,)).fetchone()
            _ident(key)
            if key in seen:
                raise ValueError("REPLAY_DUPLICATE_OPERATION")
            seen.add(key)
            expected_digest = _history_digest("alphora-replay-event-v2",
                                              self._enrollment, predecessor,
                                              seq, key, raw, receipt)
            if digest != expected_digest:
                raise ValueError("REPLAY_HISTORY_DIGEST")
            command = json.loads(raw)
            if _encode(command) != raw:
                raise ValueError("REPLAY_HISTORY_MISMATCH")
            if type(command) is list and command[:1] == ["expand_capacity_v1"]:
                cap, result = self._transition(command, cap, predecessor, seq)
            else:
                result, replacement_used = self._apply_enrolled_command(
                    venue, command, replacement_used)
            if _encode(result) != receipt:
                raise ValueError("REPLAY_HISTORY_MISMATCH")
            predecessor = expected_digest
            active = self._active_count_at_event(seq)
            if active + len(venue.open_orders()) > cap:
                raise ValueError("REPLAY_HISTORY_CAPACITY")
            self._check_buy_capacity(venue, command, active, cap)
            self._check_idle_mark_capacity(venue, command, result, active, cap)
            if not self._archive_exit_fits(venue, seq, replacement_used):
                raise ValueError("REPLAY_HISTORY_ARCHIVE_EXIT_CAPACITY")
            if self._segment_events is not None and seq % self._segment_events == 0:
                seal = self._segment_seal(venue, seq, predecessor)
                if seals[seal[0] - 1] != seal:
                    raise ValueError("REPLAY_SEGMENT_SEAL_MISMATCH")
        if anchor[0] != predecessor:
            raise ValueError("REPLAY_HISTORY_ANCHOR")
        if include_replacement:
            return venue, n, predecessor, cap, replacement_used
        return venue, n, predecessor, cap

    def execute_fixture(self, operation, command_json):
        """Apply one bounded synthetic command or replay its exact receipt.

        Caller supplies canonical JSON text, not arbitrary Python objects.
        This API is not exposed to a runner, OMS, web handler or broker.
        """
        return self._execute_fixture(operation, command_json, transition=False)

    def capacity_checkpoint_fixture(self):
        """Return current local (sequence, anchor, capacity); not an authority."""
        with self._transaction() as db:
            _, n, anchor, cap = self._rebuild_with_capacity(db)
            return n, anchor, cap

    def checkpoint_digest_fixture(self):
        """Bind validated local history and exact financial state under one lock.

        Research evidence only: a separately retained expected digest could
        detect a restored prefix, but this method neither authenticates that
        digest nor provides an admission fence, recovery or compaction.
        """
        with self._transaction() as db:
            return self._checkpoint_digest_in_transaction(db)

    def _checkpoint_digest_in_transaction(self, db):
        self._require_transaction_binding(db)
        from .replay_state_witness import replay_state_witness
        venue, n, anchor, cap = self._rebuild_with_capacity(db)
        with localcontext(_replay_context()):
            return _history_digest(
                "alphora-replay-checkpoint-fixture-v1", self._enrollment,
                n, anchor, cap, replay_state_witness(venue))

    @contextmanager
    def transaction(self):
        """Offline adapter for checkpoint admission's serialized store contract.

        Digests and commands share one SQLite transaction. Receipts are
        provisional until context exit succeeds. This supplies no gate,
        authentication or recovery. Guarded enrollments reject this public
        unguarded transaction entry; legacy enrollments remain unfenced.
        """
        if self._guarded_authority is not None:
            raise ValueError("REPLAY_GUARDED_WRITER_REQUIRED")
        with self._checkpoint_transaction() as tx:
            yield tx

    @contextmanager
    def guarded_transaction_fixture(self, gate):
        """Route a guarded enrollment through the existing checkpoint gate.

        The supplied gate must be trusted and separately retained by the
        operator. This is a synthetic API boundary, not authentication or
        protection against direct SQL, private Python methods or malicious
        gate replacement. No automatic enrollment migration or recovery.
        """
        if self._guarded_authority is None:
            raise ValueError("REPLAY_GUARDED_ENROLLMENT_REQUIRED")
        from ..session_authority_checkpoint_admission import CheckpointGuardedProviderStore
        adapter = _GuardedReplayAdapter(self)
        with CheckpointGuardedProviderStore(
                adapter, gate, authority_id=self._guarded_authority).transaction() as tx:
            yield tx

    @staticmethod
    def _require_standalone_writer(db):
        # Called only after BEGIN IMMEDIATE: enrollment and a public writer
        # cannot race across this check. Read-only fixture APIs remain open.
        if db.execute(
                "SELECT 1 FROM main.sqlite_master "
                "WHERE lower(name) IN ('book_meta', 'ledger_meta') LIMIT 1"
        ).fetchone():
            raise ValueError("COMBINED_REPLAY_OWNER_REQUIRED")

    @contextmanager
    def _checkpoint_transaction(self):
        with self._transaction() as db:
            self._require_standalone_writer(db)
            tx = _ReplayCheckpointTransaction(self, db)
            try:
                yield tx
                tx._require_active()
            finally:
                tx._active = False

    def expand_capacity_fixture(self, operation, *, old_capacity, new_capacity,
                                expected_anchor):
        """Explicitly append a bounded local transition; no implicit migration.

        Only for opt-in synthetic enrollment. A caller-supplied predecessor
        pin must match the current prefix for a new operation; exact retries
        retain their original receipt. No independently authenticated fence.
        """
        command = self._capacity_command(old_capacity, new_capacity, expected_anchor)
        return self._execute_fixture(operation, command, transition=True)

    def _capacity_command(self, old_capacity, new_capacity, expected_anchor):
        if not self._capacity_transitions:
            raise ValueError("REPLAY_TRANSITIONS_DISABLED")
        if (type(old_capacity) is not int or type(new_capacity) is not int
                or not 1 <= old_capacity < new_capacity <= MAX_EVENTS
                or type(expected_anchor) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", expected_anchor)):
            raise ValueError("INVALID_REPLAY_TRANSITION")
        return _encode(["expand_capacity_v1", old_capacity, new_capacity,
                        expected_anchor])

    def _execute_fixture(self, operation, command_json, *, transition):
        if self._guarded_authority is not None:
            raise ValueError("REPLAY_GUARDED_WRITER_REQUIRED")
        with self._transaction() as db:
            self._require_standalone_writer(db)
            return self._execute_in_transaction(db, operation, command_json,
                                                transition=transition)

    def _read_terminal_dispatch_refusal_locked(self, db, operation, command_json):
        """Read exact local replay evidence; never authorize a financial release.

        The caller must own the serialized transaction and independently bind
        command_json to immutable ledger terms. Missing history, an accepted
        order, or a client identity conflict is not terminal refusal evidence.
        This local history is not independently authenticated storage.
        """
        self._require_transaction_binding(db)
        _ident(operation)
        if (type(command_json) is not str or not command_json.isascii()
                or not 1 <= len(command_json) <= MAX_COMMAND):
            raise ValueError("REPLAY_COMMAND_BOUNDS")
        command = json.loads(command_json)
        if (_encode(command) != command_json or type(command) is not list
                or len(command) != 6 or command[0] != "dispatch"
                or command[3] not in ("BUY", "SELL")):
            raise ValueError("INVALID_REFUSAL_COMMAND")
        self._rebuild_with_capacity(db)
        previous = db.execute(
            "SELECT command, receipt FROM " + self._history_table()
            + " WHERE operation=?", (operation,)).fetchone()
        if previous is None:
            raise ValueError("MISSING_DISPATCH_REFUSAL")
        if previous[0] != command_json:
            raise ValueError("REPLAY_OPERATION_CONFLICT")
        receipt = json.loads(previous[1])
        reasons = (("INSUFFICIENT_CASH",) if command[3] == "BUY" else
                   ("INSUFFICIENT_SHARES", "SELL_FEE_EXCEEDS_PROCEEDS"))
        if (type(receipt) is not dict
                or receipt.get("client_order_id") != command[1]
                or receipt.get("broker_order_id") is not None
                or receipt.get("accepted") is not False
                or receipt.get("reason") not in reasons):
            raise ValueError("NOT_TERMINAL_DISPATCH_REFUSAL")
        return receipt

    def _execute_in_transaction(self, db, operation, command_json, *, transition,
                                report_capacity_refusal=False):
        self._require_transaction_binding(db)
        if report_capacity_refusal and not self._reserve_archive_exit:
            raise ValueError("REPLAY_ARCHIVE_EXIT_POLICY_REQUIRED")
        _ident(operation)
        if (not isinstance(command_json, str) or not command_json.isascii()
                or not 1 <= len(command_json) <= MAX_COMMAND):
            raise ValueError("REPLAY_COMMAND_BOUNDS")
        command = json.loads(command_json)
        if _encode(command) != command_json:
            raise ValueError("NONCANONICAL_REPLAY_COMMAND")
        if (type(command) is list and command[:1] == ["expand_capacity_v1"]
                and not transition):
            raise ValueError("REPLAY_TRANSITION_REQUIRES_EXPLICIT_API")
        venue, n, predecessor, cap, replacement_used = self._rebuild_with_capacity(
            db, include_replacement=True)
        previous = db.execute("SELECT command, receipt FROM " + self._history_table() +
                              " WHERE operation=?", (operation,)).fetchone()
        if previous is not None:
            if previous[0] != command_json:
                raise ValueError("REPLAY_OPERATION_CONFLICT")
            historical = json.loads(previous[1])
            return (True, historical) if report_capacity_refusal else historical
        if transition:
            cap, value = self._transition(command, cap, predecessor, n + 1)
        else:
            if self._archive_sealed and n >= MAX_ARCHIVED_HISTORY:
                if report_capacity_refusal:
                    return False, None
                raise ValueError("REPLAY_ARCHIVE_CAPACITY")
            if (n % self._segment_events if self._archive_sealed else n) >= cap:
                raise ValueError("REPLAY_CAPACITY")
            value, replacement_used = self._apply_enrolled_command(
                venue, command, replacement_used)
        result = _encode(value)
        if len(result) > MAX_RECEIPT:
            raise ValueError("REPLAY_RECEIPT_BOUNDS")
        active = self._active_count_at_event(n + 1)
        if active + len(venue.open_orders()) > cap:
            raise ValueError("REPLAY_CAPACITY")
        self._check_buy_capacity(venue, command, active, cap)
        self._check_idle_mark_capacity(venue, command, value, active, cap)
        if not self._archive_exit_fits(venue, n + 1, replacement_used):
            # venue is a detached replay; no SQL mutation has occurred yet.
            if report_capacity_refusal:
                return False, None
            raise ValueError("REPLAY_ARCHIVE_EXIT_CAPACITY")
        digest = _history_digest("alphora-replay-event-v2", self._enrollment,
                                 predecessor, n + 1, operation, command_json, result)
        db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                   (n + 1, operation, command_json, result, digest))
        if self._segment_events is not None and (n + 1) % self._segment_events == 0:
            db.execute("INSERT INTO segment_seals VALUES (?, ?, ?, ?)",
                       self._segment_seal(venue, n + 1, digest))
            if self._archive_sealed:
                # Atomic event, seal, archive move and enrollment update.
                moved = db.execute("INSERT INTO archive_events SELECT * FROM events").rowcount
                if moved != self._segment_events:
                    raise ValueError("REPLAY_ARCHIVE_SEGMENT_COUNT")
                if db.execute("DELETE FROM events").rowcount != moved:
                    raise ValueError("REPLAY_ARCHIVE_SEGMENT_COUNT")
        updated = db.execute("UPDATE enrollment SET n=?, anchor=? WHERE id=1",
                             (n + 1, digest))
        # A trigger can silently ignore either mutation or change the new
        # receipt. Rebuild against the exact intended successor before the
        # caller is allowed to acknowledge a provisional venue result.
        _, actual_n, actual_anchor, actual_cap = self._rebuild_with_capacity(db)
        if (updated.rowcount != 1
                or (actual_n, actual_anchor, actual_cap) != (n + 1, digest, cap)):
            raise ValueError("REPLAY_WRITE_MISMATCH")
        decoded = json.loads(result)
        return (True, decoded) if report_capacity_refusal else decoded

    def inspect_fixture(self):
        """Rebuild only; return a detached simulator for local inspection.

        Mutations to the returned instance cannot alter persisted state.
        This is not authenticated settlement or permission to release funds.
        """
        with self._transaction() as db:
            venue, _, _ = self._rebuild(db)
            return venue

class _GuardedReplayAdapter:
    """Private adapter for the existing checkpoint wrapper, fixture only."""

    def __init__(self, replay):
        self._replay = replay

    def transaction(self):
        return self._replay._checkpoint_transaction()


class _ReplayCheckpointTransaction:
    """Restricted, transaction-scoped fixture surface; never a runtime writer."""

    def __init__(self, store, db):
        self._store = store
        self._db = db
        self._active = True
        self._failed = False

    def _require_active(self):
        if not self._active:
            raise ValueError("REPLAY_TRANSACTION_CLOSED")
        if self._failed:
            raise ValueError("REPLAY_TRANSACTION_FAILED")

    def _run(self, fn, *args, **kwargs):
        self._require_active()
        try:
            return fn(*args, **kwargs)
        except BaseException:
            # Even a swallowed SQLite statement error may leave earlier
            # writes pending. Poison the entire scope rather than commit.
            self._failed = True
            raise

    def checkpoint_digest(self):
        return self._run(self._store._checkpoint_digest_in_transaction, self._db)

    def execute_fixture(self, operation, command_json):
        return self._run(self._store._execute_in_transaction, self._db,
                         operation, command_json, transition=False)

    def try_execute_archive_fixture(self, operation, command_json):
        """Return (False, None) for global budget refusal without journal writes.

        Only an explicitly enrolled archive exit policy permits this path.
        A refusal does not reserve an operation ID or claim venue acceptance.
        Unexpected validation/storage errors still poison the transaction.
        The gate can confirm an unchanged digest after a capacity refusal.
        """
        return self._run(self._store._execute_in_transaction, self._db,
                         operation, command_json, transition=False,
                         report_capacity_refusal=True)

    def expand_capacity_fixture(self, operation, *, old_capacity, new_capacity,
                                expected_anchor):
        command = self._run(self._store._capacity_command, old_capacity,
                            new_capacity, expected_anchor)
        return self._run(self._store._execute_in_transaction, self._db,
                         operation, command, transition=True)
