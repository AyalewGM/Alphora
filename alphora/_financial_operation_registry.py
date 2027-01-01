"""V3 replacement registry prerequisite; NOT execution authority.

Only an externally provisioned, independently trusted registry is supported.
No enrollment, migration, activation, finalization, recovery or retry.
V2 and the OMS do not consume this format. Do not call these functions while
holding a lock on the same registry. Filesystem evidence is not authentication;
the eventual common owner must bind the actual connection and trusted digest.
"""
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
import os
import re

from ._independent_veto_prepare import (
    _identity, _open, _read_locked, _prepare_registered_veto,
)

_ERROR = "FINANCIAL_OPERATION_REGISTRY_UNVERIFIED"
_V2_PENDING_PREFIX = "v2-observation-"
_V3_PENDING_PREFIX = "v3-observation-"
_OPERATION_DDL = """CREATE TABLE veto_registry_v3 (
    id INTEGER PRIMARY KEY CHECK (id=1),
    portfolio TEXT NOT NULL,
    authority TEXT NOT NULL,
    authority_path TEXT NOT NULL,
    epoch TEXT NOT NULL,
    veto TEXT,
    financial_path TEXT NOT NULL,
    financial_device INTEGER NOT NULL CHECK (financial_device>=0),
    financial_inode INTEGER NOT NULL CHECK (financial_inode>0),
    revision INTEGER NOT NULL CHECK (revision>=0),
    commitment TEXT NOT NULL,
    operation TEXT,
    expected TEXT,
    commit_started INTEGER NOT NULL CHECK (commit_started IN (0,1)),
    CHECK (expected IS NULL OR operation IS NOT NULL),
    CHECK (commit_started=0 OR expected IS NOT NULL)
)"""


# Explicitly provisioned at empty V2 registry genesis only. No runtime
# schema creation, migration or inference of missing terminal evidence.
_TERMINAL_DDL = """CREATE TABLE veto_registry_v3_terminal (
    revision INTEGER PRIMARY KEY CHECK (revision>0),
    operation TEXT NOT NULL,
    predecessor TEXT NOT NULL,
    commitment TEXT NOT NULL,
    CHECK (predecessor<>commitment)
)"""


def _terminal_enabled(db):
    if not db.in_transaction:
        raise ValueError(_ERROR)
    catalog = db.execute(
        "SELECT type,name,tbl_name,sql FROM main.sqlite_master ORDER BY name"
    ).fetchall()
    base = [("table", "veto_registry_v3", "veto_registry_v3", _OPERATION_DDL)]
    if catalog == base:
        return False
    if catalog == base + [("table", "veto_registry_v3_terminal",
                           "veto_registry_v3_terminal", _TERMINAL_DDL)]:
        return True
    raise ValueError(_ERROR)


def _terminal_record(db, revision):
    _revision(revision)
    if not _terminal_enabled(db) or revision == 0:
        raise ValueError(_ERROR)
    row = db.execute(
        "SELECT revision,operation,predecessor,commitment "
        "FROM main.veto_registry_v3_terminal WHERE revision=?", (revision,)
    ).fetchone()
    if (row is None or row[0] != revision
            or type(row[1]) is not str
            or not row[1].startswith((_V2_PENDING_PREFIX, _V3_PENDING_PREFIX))):
        raise ValueError(_ERROR)
    prefix = (_V3_PENDING_PREFIX if row[1].startswith(_V3_PENDING_PREFIX)
              else _V2_PENDING_PREFIX)
    # Only the restricted first V3 observation can be finalized.
    if prefix == _V3_PENDING_PREFIX and revision != 1:
        raise ValueError(_ERROR)
    _digest(row[1][len(prefix):])
    if _digest(row[2]) == _digest(row[3]):
        raise ValueError(_ERROR)
    return row


def _digest(value):
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError(_ERROR)
    return value


def _legacy_operation(value):
    """Reserve the typed PENDING namespace from legacy mutation."""
    _identity(value)
    if value.startswith((_V2_PENDING_PREFIX, _V3_PENDING_PREFIX)):
        raise ValueError(_ERROR)
    return value


def _v2_pending_token(expected_row, expected_catalog, candidate,
                      checkpoint_revision, policy_receipt, deadline_ns, *, require_terminal):
    """Bind exact typed pins to the durable operation field, not authority.

    Reconstruct only from independently trusted original inputs. This public
    hash is not authentication. A monotonic deadline does not establish
    freshness after reboot; no restart authorization is supplied here.
    """
    import hashlib
    import json
    from ._receipt_persistence_v2 import _values

    _revision(checkpoint_revision)
    _digest(policy_receipt)
    _revision(deadline_ns)
    if type(require_terminal) is not bool:
        raise ValueError(_ERROR)
    payload = ("alphora-v2-observation-pending-v2", require_terminal, expected_row,
               expected_catalog, _values(candidate), checkpoint_revision,
               policy_receipt, deadline_ns)
    return _V2_PENDING_PREFIX + hashlib.sha256(json.dumps(
        payload, ensure_ascii=True, separators=(",", ":"),
        allow_nan=False).encode("ascii")).hexdigest()


def _revision(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError(_ERROR)
    return value


def _advanceable_revision(value):
    # A pending operation must have a representable successor revision.
    # Reading exhausted state and publishing LOSS remain available.
    _revision(value)
    if value == 2**63 - 1:
        raise ValueError(_ERROR)
    return value


def _path(raw):
    if (type(raw) is not str or not raw or not os.path.isabs(raw)
            or os.path.normpath(raw) != raw):
        raise ValueError(_ERROR)
    return Path(raw)


def _read(db, identity, *, require_terminal=None):
    terminal = _terminal_enabled(db)
    if require_terminal is not None and terminal is not require_terminal:
        raise ValueError(_ERROR)
    rows = db.execute("SELECT * FROM main.veto_registry_v3 LIMIT 2").fetchall()
    if len(rows) != 1:
        raise ValueError(_ERROR)
    row = rows[0]
    if row[:3] != (1, *identity[:2]) or row[4] != identity[2]:
        raise ValueError(_ERROR)
    _path(row[3])
    _path(row[6])
    if type(row[7]) is not int or row[7] < 0 or type(row[8]) is not int or row[8] <= 0:
        raise ValueError(_ERROR)
    _revision(row[9])
    _digest(row[10])
    for token in (row[5], row[11]):
        if token is not None:
            _identity(token)
    if row[12] is not None:
        _digest(row[12])
        if row[11] is None or row[12] == row[10]:
            raise ValueError(_ERROR)
    if type(row[13]) is not int or row[13] not in (0, 1) or (row[13] and row[12] is None):
        raise ValueError(_ERROR)
    if terminal:
        # A terminal-enabled registry has a complete prefix from empty
        # genesis. Legacy mutations cannot produce a new revision or a
        # legacy PENDING token in this format.
        from ._receipt_transition_v2 import _MAX_HISTORY
        count, low, high = db.execute(
            "SELECT count(*),min(revision),max(revision) "
            "FROM main.veto_registry_v3_terminal"
        ).fetchone()
        if (row[9] > _MAX_HISTORY or count != row[9]
                or (low, high) != ((1, row[9]) if row[9] else (None, None))
                or (row[11] is not None and
                    not row[11].startswith((_V2_PENDING_PREFIX, _V3_PENDING_PREFIX)))):
            raise ValueError(_ERROR)
        if row[11] is not None:
            prefix = (_V3_PENDING_PREFIX if row[11].startswith(_V3_PENDING_PREFIX)
                      else _V2_PENDING_PREFIX)
            # V3 is restricted to its first observation until a typed
            # terminal witness and subsequent-revision recovery exist.
            if prefix == _V3_PENDING_PREFIX and row[9] != 0:
                raise ValueError(_ERROR)
            _digest(row[11][len(prefix):])
        if row[9]:
            terminal_row = _terminal_record(db, row[9])
            if terminal_row[3] != row[10]:
                raise ValueError(_ERROR)
            if terminal_row[1].startswith(_V3_PENDING_PREFIX) and row[11] is not None:
                raise ValueError(_ERROR)
    return row


def _require_enrollment(row, expected):
    """Compare immutable enrollment fields against the original external pin.

    LOSS, revision and operation state are checked by their own transitions.
    None is retained only for unpinned restricted fixtures; an enrolled
    composition must carry the same non-None pin through every boundary.
    This comparison is not external registry authentication or rollback proof.
    """
    if expected is not None and (
            type(expected) is not tuple or len(expected) != 8
            or row[:5] + row[6:9] != expected):
        raise ValueError(_ERROR)


def _store(registry, row, store):
    authority, expected = _path(row[3]), _path(row[6])
    actual = Path(store).absolute()
    if (actual != expected or actual.resolve(strict=True) != actual
            or authority.resolve(strict=True) != authority
            or not authority.is_file()
            or authority.samefile(registry) or actual.samefile(registry)
            or actual.samefile(authority)):
        raise ValueError(_ERROR)
    stat = actual.stat()
    if not actual.is_file() or (stat.st_dev, stat.st_ino) != row[7:9]:
        raise ValueError(_ERROR)


def _transition(registry, identity, transform, store=None, *, require_terminal=None):
    """Exact pre/post verification and cold readback; failure means uncertainty."""
    identity = tuple(map(_identity, identity))
    if identity[0] == identity[1]:
        raise ValueError(_ERROR)
    registry = Path(registry).absolute()
    if registry.resolve(strict=True) != registry:
        raise ValueError(_ERROR)
    with closing(_open(registry)) as db:
        db.execute("BEGIN IMMEDIATE")
        old = _read(db, identity, require_terminal=require_terminal)
        if store is not None:
            _store(registry, old, store)
        sql, args, new = transform(old)
        before = db.total_changes
        cursor = db.execute(sql, args)
        if (cursor.rowcount != 1 or db.total_changes - before != 1
                or _read(db, identity, require_terminal=require_terminal) != new):
            raise ValueError(_ERROR)
        if store is not None:
            _store(registry, new, store)
        db.commit()
    with closing(_open(registry)) as db:
        db.execute("BEGIN IMMEDIATE")
        if _read(db, identity, require_terminal=require_terminal) != new:
            raise ValueError(_ERROR)
        if store is not None:
            _store(registry, new, store)
    return new


def _prearm_operation(registry, *, portfolio, authority, epoch, store,
                      revision, prior, operation, _expected_row=None):
    """Durable PENDING before financial mutation; does not authorize a write."""
    _advanceable_revision(revision)
    _digest(prior)
    _legacy_operation(operation)
    if store is None:
        raise ValueError(_ERROR)

    def transform(row):
        if _expected_row is not None and row != _expected_row:
            raise ValueError(_ERROR)
        if row[5] is not None or row[9:] != (revision, prior, None, None, 0):
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET operation=? WHERE id=1 "
                "AND revision=? AND commitment=? AND veto IS NULL "
                "AND operation IS NULL AND expected IS NULL AND commit_started=0",
                (operation, revision, prior), row[:11] + (operation, None, 0))

    return _transition(registry, (portfolio, authority, epoch), transform, store)


def _pinned_authority_path(registry, enrollment):
    """Select the independently provisioned V2 veto store from the original pin.

    This is local cooperating-writer evidence only; it is not proof of
    deployment identity, monitor health, or rollback-resistant enrollment.
    Never create or repair the store on demand.
    """
    path = _path(enrollment[3])
    try:
        if (path.resolve(strict=True) != path or not path.is_file()
                or path.samefile(registry)):
            raise ValueError(_ERROR)
    except OSError as error:
        raise ValueError(_ERROR) from error
    return path


@contextmanager
def _pinned_authority_clear(registry, enrollment):
    """Hold the independent veto lock across the registry boundary.

    Pinned operations order locks authority then registry (or financial,
    authority, registry at the final fence). Never open the financial
    store while holding only this authority lock.
    """
    path = _pinned_authority_path(registry, enrollment)
    with closing(_open(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            state = _read_locked(db, enrollment[1], enrollment[2], 0)
        except ValueError as error:
            raise ValueError(_ERROR) from error
        if state != (0, "CLEAR", None):
            raise ValueError(_ERROR)
        yield


def _prearm_pinned_operation(registry, *, expected_row, expected_catalog,
                             operation):
    """Publish PENDING before opening or inspecting the financial store.

    Restricted owner prerequisite: the caller must authenticate the registry
    location and continuity, complete expected registry row, and catalog
    independently of BOTH candidate stores. Trusted directories and
    cooperating writers only. No authentication, enrollment, recovery,
    settlement, financial DML, or permission to dispatch is supplied here.
    Never derive expected_row or catalog from a request or stale target.
    Release the registry lock after durable publication, before acquiring the
    financial lock; subsequent joint verification uses financial-then-registry
    order, consistent with the V3 fence. A missing, stale or invalid store
    intentionally leaves PENDING; never clear or blindly retry after failure.
    """
    return _prearm_pinned_operation_impl(
        registry, expected_row=expected_row, expected_catalog=expected_catalog,
        operation=_legacy_operation(operation))


def _prearm_pinned_v2_observation(registry, *, expected_row, expected_catalog,
                                  candidate, expected_checkpoint_revision,
                                  expected_policy_receipt, deadline_ns, require_terminal):
    """Typed observation prearm only; no mark, financial DML or commit authority.

    The trusted caller must independently authenticate the enrollment, full
    predecessor and catalog, candidate scope/session/policy revisions,
    checkpoint revision/policy receipt and deadline. Do not reconstruct
    these pins from the target. This reuses the V3 PENDING transition and
    opens the pinned store itself under BEGIN IMMEDIATE. On any failure
    after PENDING, preserve it for reconciliation. Legacy prearm and all
    existing financial commit fences still reject V2.
    """
    from time import monotonic_ns
    from ._receipt_persistence_v2 import _values, _require_v2_catalog
    from ._receipt_transition_v2 import _MAX_HISTORY
    _values(candidate)
    # Logical capacity only; physical and safety headroom remain separate gates.
    if candidate.successor > _MAX_HISTORY:
        raise ValueError(_ERROR)
    if expected_catalog is None:
        raise ValueError(_ERROR)
    _require_v2_catalog(expected_catalog)
    _revision(expected_checkpoint_revision)
    _digest(expected_policy_receipt)
    if type(deadline_ns) is not int or monotonic_ns() >= deadline_ns:
        raise ValueError(_ERROR)
    token = _v2_pending_token(expected_row, expected_catalog, candidate,
                              expected_checkpoint_revision, expected_policy_receipt,
                              deadline_ns, require_terminal=require_terminal)
    return _prearm_pinned_operation_impl(
        registry, expected_row=expected_row, expected_catalog=expected_catalog,
        operation=token, v2=(candidate, expected_checkpoint_revision,
                             expected_policy_receipt, deadline_ns),
        require_terminal=require_terminal)


def _prearm_pinned_operation_impl(registry, *, expected_row, expected_catalog,
                                  operation, v2=None, require_terminal=None):
    from ._financial_connection_policy import _open_enrolled_financial_connection
    from ._financial_preflight import _financial_state_commitment_locked

    if (type(expected_row) is not tuple or len(expected_row) != 14
            or type(expected_row[0]) is not int or expected_row[0] != 1
            or expected_catalog is None or expected_row[5] is not None
            or expected_row[11:] != (None, None, 0)):
        raise ValueError(_ERROR)
    from ._receipt_persistence_v2 import _reject_unsupported_receipt_catalog
    if v2 is None:
        _reject_unsupported_receipt_catalog(expected_catalog)
    portfolio, authority, epoch = tuple(map(
        _identity, (expected_row[1], expected_row[2], expected_row[4])))
    if portfolio == authority:
        raise ValueError(_ERROR)
    revision, prior = _advanceable_revision(expected_row[9]), _digest(expected_row[10])
    _identity(operation)
    store = _path(expected_row[6])
    identity = (portfolio, authority, epoch)
    if v2 is not None:
        candidate, checkpoint_revision, policy_receipt, deadline_ns = v2
        if (candidate.scope[:3] != identity or candidate.successor != revision + 1
                or operation != _v2_pending_token(
                    expected_row, expected_catalog, candidate, checkpoint_revision,
                    policy_receipt, deadline_ns, require_terminal=require_terminal)):
            raise ValueError(_ERROR)
    pending = expected_row[:11] + (operation, None, 0)

    def prepare(row):
        if row != expected_row:
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET operation=? WHERE id=1 "
                "AND revision=? AND commitment=? AND veto IS NULL "
                "AND operation IS NULL AND expected IS NULL AND commit_started=0",
                (operation, revision, prior), pending)

    # Do not inspect the financial or authority path in this transition.
    # Independently provisioned authority must be CLEAR as well as the exact pin.
    # _transition commits and cold-reads the new row before returning.
    enrollment = expected_row[:5] + expected_row[6:9]
    with _pinned_authority_clear(registry, enrollment):
        _transition(registry, identity, prepare, require_terminal=require_terminal)
    # The independent pin, not candidate file metadata, selects the store.
    with _open_enrolled_financial_connection(
            str(store), device=expected_row[7], inode=expected_row[8]) as db:
        db.execute("BEGIN IMMEDIATE")
        if _financial_state_commitment_locked(db, expected_catalog) != prior:
            raise ValueError(_ERROR)
        if v2 is not None:
            from time import monotonic_ns
            from ._receipt_persistence_v2 import (
                _v2_history_locked, _v2_content_and_economics_locked,
            )
            from .session_equity import SessionEquityCheckpoint
            history = _v2_history_locked(db, expected_catalog)
            state = SessionEquityCheckpoint(db)._snapshot_in_transaction()
            if (len(history) != revision
                    or any(row.instance == candidate.instance or
                           (row.scope, row.session_revision, row.policy_revision)
                           != (candidate.scope, candidate.session_revision,
                               candidate.policy_revision) for row in history)
                    or (history and
                        (history[-1].expected, history[-1].economic_expected)
                        != (candidate.prior, candidate.economic_prior))
                    or _v2_content_and_economics_locked(db, expected_catalog)
                        != (candidate.prior, candidate.economic_prior)
                    or state.session_id != candidate.scope[3]
                    or state.revision != checkpoint_revision
                    or state.policy_receipt != policy_receipt
                    or state.halted or state.permanent_veto_reason is not None
                    or monotonic_ns() >= deadline_ns):
                raise ValueError(_ERROR)
        registry = Path(registry).absolute()
        # Preserve legacy behavior; V2 also rechecks the independent LOSS
        # authority under financial -> authority -> registry lock order.
        authority_lock = (nullcontext() if v2 is None else
                          _pinned_authority_clear(registry, enrollment))
        with authority_lock, closing(_open(registry)) as registry_db:
            registry_db.execute("BEGIN IMMEDIATE")
            if (_read(registry_db, identity, require_terminal=require_terminal) != pending
                    or (v2 is not None and monotonic_ns() >= deadline_ns)):
                raise ValueError(_ERROR)
            _store(registry, pending, store)
    return pending


def _stage_expected(registry, *, portfolio, authority, epoch, store,
                    revision, prior, operation, expected, expected_enrollment=None):
    """One-time staging before financial COMMIT; no-op digest is ambiguous."""
    _advanceable_revision(revision)
    _digest(prior)
    _legacy_operation(operation)
    _digest(expected)
    if store is None or expected == prior:
        raise ValueError(_ERROR)

    def transform(row):
        _require_enrollment(row, expected_enrollment)
        if row[5] is not None or row[9:] != (revision, prior, operation, None, 0):
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET expected=? WHERE id=1 "
                "AND revision=? AND commitment=? AND operation=? "
                "AND veto IS NULL AND expected IS NULL AND commit_started=0",
                (expected, revision, prior, operation), row[:12] + (expected, 0))

    return _transition(registry, (portfolio, authority, epoch), transform, store)


def _publish_loss(registry, *, portfolio, authority, epoch, token):
    """Sticky independent veto; preserve pending evidence even if store is absent."""
    _identity(token)

    def transform(row):
        if row[5] is not None:
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET veto=? WHERE id=1 AND veto IS NULL",
                (token,), row[:5] + (token,) + row[6:])

    return _transition(registry, (portfolio, authority, epoch), transform)


def _publish_pinned_loss(registry, *, expected_row, token, require_terminal=None):
    """Publish or confirm a sticky LOSS using independent enrollment evidence.

    The caller must authenticate the registry path, enrollment pin, observed
    LOSS and stable token independently of the candidate databases. This is
    a restricted publication primitive, not a monitor, retry queue or BUY
    authority. The independent V2 store is latched before registry publication. It intentionally never opens the financial store. A busy or
    uncertain registry raises; the caller must retain the unresolved veto and
    must not infer permission from the absence of a committed token.

    A later revision in the same enrolled epoch does not cancel a LOSS.
    A lower revision or different commitment at the pinned revision is
    rejected. Same-token replay only confirms the identical sticky veto;
    it never replaces another token, clears pending work, or grants admission.
    """
    if (type(expected_row) is not tuple or len(expected_row) != 14
            or type(expected_row[0]) is not int or expected_row[0] != 1):
        raise ValueError(_ERROR)
    _identity(token)
    portfolio, authority, epoch = tuple(map(
        _identity, (expected_row[1], expected_row[2], expected_row[4])))
    minimum_revision = _revision(expected_row[9])
    prior = _digest(expected_row[10])
    enrollment = expected_row[:5] + expected_row[6:9]
    if expected_row[5] not in (None, token):
        raise ValueError(_ERROR)

    def transform(row):
        _require_enrollment(row, enrollment)
        if (row[9] < minimum_revision
                or (row[9] == minimum_revision and row[10] != prior)
                or row[5] not in (None, token)):
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET veto=? WHERE id=1 "
                "AND (veto IS NULL OR veto=?)",
                (token, token), row[:5] + (token,) + row[6:])

    # Persist the independently provisioned one-way veto FIRST. If the
    # registry is busy or the process dies after this write, a fresh pinned
    # admission must reject the old CLEAR registry row. A failed authority
    # write itself is still unresolved; an authenticated monitor must
    # invalidate eligibility before observing. No clearing path is added.
    path = _pinned_authority_path(registry, enrollment)
    try:
        _prepare_registered_veto(path, portfolio=portfolio, authority=authority,
                                 minimum_generation=0, token=token)
    except ValueError as error:
        raise ValueError(_ERROR) from error
    # Check the pinned mode only after the independent latch. Schema damage
    # must not prevent that one-way safety write, but must prevent claiming
    # successful registry publication or cold confirmation.
    return _transition(registry, (portfolio, authority, epoch), transform,
                       require_terminal=require_terminal)


def _observe_after_pinned_prearm(registry, *, expected_row, expected_catalog,
                                 operation, loss_token, observe, deadline_ns):
    """Restricted synchronous observation prerequisite, not execution authority.

    A trusted owner must select and authenticate the observer, session/marks,
    registry and deadline independently. Never call the observer before the
    durable PENDING transition. If observation, publication or readback fails,
    PENDING is intentionally irreversible in this slice. A positive return
    is the exact pending row, not a reusable CLEAR receipt or dispatch permit.
    The caller must still enforce freshness and LOSS at the final commit
    fence. Legacy entry points do not yet consume this prerequisite.
    """
    from time import monotonic_ns

    _identity(loss_token)
    if (not callable(observe) or type(deadline_ns) is not int
            or deadline_ns <= monotonic_ns()):
        raise ValueError(_ERROR)
    pending = _prearm_pinned_operation(
        registry, expected_row=expected_row, expected_catalog=expected_catalog,
        operation=operation)
    # Prearm can take time or fail its cold readback. Do not start an
    # observation in either case; an acknowledged PENDING is never cleared.
    if monotonic_ns() >= deadline_ns:
        raise ValueError(_ERROR)
    result = observe()
    # Only an explicit negative observation is a LOSS. Unknown observations
    # remain PENDING and must not be relabelled as successful publication.
    if result is False:
        _publish_pinned_loss(registry, expected_row=pending, token=loss_token)
        raise ValueError(_ERROR)
    if result is not True or monotonic_ns() >= deadline_ns:
        raise ValueError(_ERROR)
    identity = (pending[1], pending[2], pending[4])
    # LOSS publication writes the independent authority before the registry.
    # A registry-only readback could therefore accept a positive observation
    # during that gap (or after failed registry publication). Recheck both
    # stores under their established authority -> registry lock order. The
    # result is still provisional; the final financial fence must recheck.
    enrollment = pending[:5] + pending[6:9]
    with _pinned_authority_clear(registry, enrollment), closing(_open(registry)) as db:
        db.execute("BEGIN IMMEDIATE")
        if (_read(db, identity) != pending
                or monotonic_ns() >= deadline_ns):
            raise ValueError(_ERROR)
    return pending


class _StagedCommitFence:
    """Restricted V3 COMMIT/LOSS serialization, not admission authority.

    Only the common financial owner may consume this fence. The caller must
    independently authenticate registry, financial connection and staged
    digest. All participating loss writers must use this same registry.
    Lock order for this slice: financial writer then V3 registry; do not
    nest inside V2 epoch or call registry mutations while the fence is held.
    PENDING remains durable on either outcome. The first eligible fence
    durably consumes the staged attempt before financial COMMIT. A crash,
    refusal or uncertain acknowledgement after consumption requires recovery;
    a fresh fence cannot retry. No finalization or authentication here.
    An optional independently supplied catalog binds both digests to the
    actual common-owner connection. Unbound fixtures remain experimental;
    neither mode authenticates enrollment or enables the runtime. Receipt-bearing
    catalogs additionally require exactly one matching successor receipt with an
    unchanged predecessor history before durable attempt consumption. The
    receipt-bearing mode requires a separately trusted request digest;
    the caller must authenticate it, not derive it from provisional rows.
    The fence is for a single trusted owner, not a shared thread-safe handle.
    """

    def __init__(self, registry, *, portfolio, authority, epoch, store,
                 revision, prior, operation, expected, expected_catalog=None,
                 trusted_request_digest=None, expected_enrollment=None,
                 observation_deadline_ns=None):
        self._expected_enrollment = expected_enrollment
        self._observation_deadline_ns = observation_deadline_ns
        self._require_observation_fresh()
        self._registry = Path(registry).absolute()
        self._identity = tuple(map(_identity, (portfolio, authority, epoch)))
        if self._identity[0] == self._identity[1] or store is None:
            raise ValueError(_ERROR)
        self._store_path = Path(store).absolute()
        self._state = (_advanceable_revision(revision), _digest(prior),
                       _legacy_operation(operation), _digest(expected))
        if self._state[1] == self._state[3]:
            raise ValueError(_ERROR)
        self._used = False
        from ._receipt_persistence_v2 import _reject_unsupported_receipt_catalog
        if expected_catalog is not None:
            _reject_unsupported_receipt_catalog(expected_catalog)
        self._expected_catalog = expected_catalog
        self._bound_db = None
        self._prior_receipts = None
        self._trusted_request_digest = (None if trusted_request_digest is None
                                        else _digest(trusted_request_digest))

    def _require_observation_fresh(self):
        # Restricted callers that provide an observation deadline must not
        # carry it across an expired final commit fence. Other experimental
        # fences still have no observation authority and are not runtime-safe.
        from time import monotonic_ns

        deadline = self._observation_deadline_ns
        if deadline is not None and (type(deadline) is not int
                                     or monotonic_ns() >= deadline):
            raise ValueError(_ERROR)

    def _verify_commitment(self, financial_db, expected):
        from ._financial_preflight import _financial_state_commitment_locked
        if _financial_state_commitment_locked(
                financial_db, self._expected_catalog) != expected:
            raise ValueError(_ERROR)

    def _require_connection(self, financial_db):
        # Connection path evidence is not rollback-resistant authentication.
        rows = financial_db.execute("PRAGMA database_list").fetchall()
        if (not financial_db.in_transaction or len(rows) != 1
                or rows[0][1] != "main" or not rows[0][2]
                or Path(rows[0][2]).absolute() != self._store_path
                or self._registry.resolve(strict=True) != self._registry):
            raise ValueError(_ERROR)
    def _require_unconsumed(self, financial_db):
        """Reject stale attempts before the common owner exposes callbacks.

        This is an eligibility check, not a reservation or authorization.
        Release the registry lock before returning; hold() must still consume
        and recheck, including LOSS that arrives after this check.
        """
        if self._used:
            raise ValueError(_ERROR)
        self._require_observation_fresh()
        self._require_connection(financial_db)
        authority = (nullcontext() if self._expected_enrollment is None else
                     _pinned_authority_clear(self._registry, self._expected_enrollment))
        with authority, closing(_open(self._registry)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = _read(db, self._identity)
            _require_enrollment(row, self._expected_enrollment)
            _store(self._registry, row, self._store_path)
            if row[5] is not None or row[9:] != (*self._state, 0):
                raise ValueError(_ERROR)
        if self._expected_catalog is not None:
            if self._bound_db is not None:
                raise ValueError(_ERROR)
            self._verify_commitment(financial_db, self._state[1])
            # A receipt-bearing catalog must carry the exact predecessor history.
            # Legacy synthetic catalogs without receipts remain restricted fixtures.
            from ._financial_operation_receipt import _receipt_history_locked
            if any(row[0] == "table" and row[1] == "financial_operation_receipts_v1"
                   for row in self._expected_catalog[2]):
                if self._trusted_request_digest is None:
                    raise ValueError(_ERROR)
                history = _receipt_history_locked(financial_db, self._expected_catalog)
                if (len(history) != self._state[0]
                        or any(row[1:4] != self._identity for row in history)):
                    raise ValueError(_ERROR)
                self._prior_receipts = history
            self._bound_db = financial_db

    @contextmanager
    def hold(self, financial_db):
        # A fence is one-shot even on rejection or uncertain acknowledgement.
        if self._used:
            raise ValueError(_ERROR)
        self._used = True
        self._require_connection(financial_db)
        if self._expected_catalog is not None:
            if self._bound_db is not financial_db:
                raise ValueError(_ERROR)
            self._verify_commitment(financial_db, self._state[3])
            if self._prior_receipts is not None:
                from ._financial_operation_receipt import _receipt_history_locked
                history = _receipt_history_locked(financial_db, self._expected_catalog)
                revision, prior, operation, _ = self._state
                # The staged digest alone does not establish receipt semantics.
                # Require one exact successor, with unchanged predecessor rows.
                if (len(history) != revision + 1
                        or history[:-1] != self._prior_receipts
                        or history[-1] != (revision + 1, *self._identity,
                                           operation, prior, self._trusted_request_digest)):
                    raise ValueError(_ERROR)
        # Burn the attempt durably before allowing any financial COMMIT.
        # Never reset the marker, even when the financial write rolls back.
        # The intervening unlocked interval is safe for cooperating LOSS
        # writers: the next transaction rechecks the complete consumed row.
        def consume(row):
            self._require_observation_fresh()
            _require_enrollment(row, self._expected_enrollment)
            if row[5] is not None or row[9:] != (*self._state, 0):
                raise ValueError(_ERROR)
            return ("UPDATE main.veto_registry_v3 SET commit_started=1 "
                    "WHERE id=1 AND commit_started=0 AND veto IS NULL",
                    (), row[:13] + (1,))

        consumed = _transition(self._registry, self._identity, consume,
                               self._store_path)
        authority = (nullcontext() if self._expected_enrollment is None else
                     _pinned_authority_clear(self._registry, self._expected_enrollment))
        with authority, closing(_open(self._registry)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = _read(db, self._identity)
            _require_enrollment(row, self._expected_enrollment)
            _store(self._registry, row, self._store_path)
            if row != consumed or row[5] is not None or row[9:] != (*self._state, 1):
                raise ValueError(_ERROR)
            self._require_observation_fresh()
            # No registry connection escapes. The same-registry LOSS writer
            # cannot commit while this lock is held. A busy LOSS attempt is
            # not durable publication and must not be reported as one.
            yield
            if _read(db, self._identity) != row:
                raise ValueError(_ERROR)
            _store(self._registry, row, self._store_path)
            # Closing releases the read-only transaction. An error here
            # after financial COMMIT means uncertainty, never a blind retry.

def _commit_fresh_pinned_v2_observation(
        registry, *, original_row, expected_catalog, candidate, expected,
        expected_checkpoint_revision, expected_policy_receipt, deadline_ns,
        equity, mark_receipt, reconciled, marks_verified, require_terminal):
    """Restricted same-invocation observation writer, not an OMS entry point.

    Original enrollment, catalog, mark, full successor and freshness pins
    must be independently authenticated for THIS invocation. The caller
    must not reuse a monotonic deadline from an earlier boot. No resumed
    PENDING, automatic retry or physical capacity guarantee. An observed
    fresh LOSS rolls back provisional financial writes and latches the
    independent veto; interrupted publication remains quarantined.
    Never enable this helper in the runtime before those gates are accepted.
    The only DML is the existing positive checkpoint/receipt stage and
    one exact registry consumption; finalization is separate reconciliation.
    """
    from time import monotonic_ns
    from ._financial_connection_policy import _open_enrolled_financial_connection
    from ._financial_preflight import _financial_state_commitment_locked
    from ._receipt_persistence_v2 import (
        _stage_v2_positive_observation_locked, _V2ObservedLoss,
    )

    def fresh():
        if type(deadline_ns) is not int or monotonic_ns() >= deadline_ns:
            raise ValueError(_ERROR)

    fresh()
    expected = _digest(expected)
    if (type(original_row) is not tuple or len(original_row) != 14
            or expected == original_row[10]):
        raise ValueError(_ERROR)
    # No separate resume path: this exact prearm must succeed in this call.
    pending = _prearm_pinned_v2_observation(
        registry, expected_row=original_row, expected_catalog=expected_catalog,
        candidate=candidate, expected_checkpoint_revision=expected_checkpoint_revision,
        expected_policy_receipt=expected_policy_receipt, deadline_ns=deadline_ns,
        require_terminal=require_terminal)
    registry = Path(registry).absolute()
    store = _path(original_row[6])
    identity = (original_row[1], original_row[2], original_row[4])
    enrollment = original_row[:5] + original_row[6:9]
    consumed = pending[:12] + (expected, 1)

    def consume(row):
        fresh()
        if row != pending:
            raise ValueError(_ERROR)
        return ("UPDATE main.veto_registry_v3 SET expected=?, commit_started=1 "
                "WHERE id=1 AND operation=? AND expected IS NULL "
                "AND commit_started=0 AND veto IS NULL",
                (expected, pending[11]), consumed)

    try:
        with _open_enrolled_financial_connection(
                str(store), device=original_row[7], inode=original_row[8]) as db:
            db.execute("BEGIN IMMEDIATE")
            # No mutable handle escapes. Serialize cooperating LOSS writers
            # across provisional staging, durable consumption and COMMIT.
            with _pinned_authority_clear(registry, enrollment):
                with closing(_open(registry)) as check:
                    check.execute("BEGIN IMMEDIATE")
                    if _read(check, identity, require_terminal=require_terminal) != pending:
                        raise ValueError(_ERROR)
                    _store(registry, pending, store)
                fresh()
                _stage_v2_positive_observation_locked(
                    db, expected_catalog, candidate=candidate,
                    pinned_full_prior=original_row[10], pinned_full_expected=expected,
                    equity=equity, mark_receipt=mark_receipt,
                    expected_checkpoint_revision=expected_checkpoint_revision,
                    reconciled=reconciled, marks_verified=marks_verified)
                fresh()
                # Burn the one-shot marker before financial COMMIT. Any failure
                # from here leaves durable containment; never reset or replay.
                if _transition(registry, identity, consume, store, require_terminal=require_terminal) != consumed:
                    raise ValueError(_ERROR)
                with closing(_open(registry)) as check:
                    check.execute("BEGIN IMMEDIATE")
                    if _read(check, identity, require_terminal=require_terminal) != consumed:
                        raise ValueError(_ERROR)
                    _store(registry, consumed, store)
                    if (_financial_state_commitment_locked(db, expected_catalog)
                            != expected):
                        raise ValueError(_ERROR)
                    fresh()
                    db.commit()
                    if db.in_transaction or _read(check, identity, require_terminal=require_terminal) != consumed:
                        raise ValueError(_ERROR)
    except _V2ObservedLoss:
        # Financial and CLEAR-authority locks have unwound. The stage
        # rolled back its provisional checkpoint and receipt. PENDING
        # already blocks new work if independent publication is interrupted.
        import hashlib
        import json
        payload = ("alphora-v2-observed-loss-v1", pending[11],
                   mark_receipt, str(equity))
        loss_token = "v2-loss-" + hashlib.sha256(json.dumps(
            payload, ensure_ascii=True, separators=(",", ":"),
            allow_nan=False).encode("ascii")).hexdigest()
        _publish_pinned_loss(registry, expected_row=pending, token=loss_token,
                             require_terminal=require_terminal)
        raise
    # Consumed-attempt evidence only; finalizer must cold-verify it.
    return consumed
