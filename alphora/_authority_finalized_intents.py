"""Versioned independent-authority history prerequisite, not runtime authority.

The enrolled owner must provision this table in a new authority format (never
migrate V3 implicitly), hold its write transaction, and atomically advance its
current pointer alongside the append. The current checkpoint and pending intent
must be independently authenticated, including continuity against rollback.
A returned checkpoint is a proposal, not trusted evidence of a commit.
No pending registration, attempt consumption, external monotonic checkpoint
provider, financial DML, dispatch or runtime activation is implemented here.
"""
import hashlib
import json

from ._financial_operation_registry import _advanceable_revision, _digest
from ._independent_veto_prepare import _identity

_ERROR = "AUTHORITY_INTENT_HISTORY_UNVERIFIED"
_TABLE = "authority_finalized_intents_v1"
_DDL = """CREATE TABLE authority_finalized_intents_v1 (
    successor INTEGER PRIMARY KEY CHECK (successor>0),
    operation TEXT NOT NULL UNIQUE,
    evidence TEXT NOT NULL
)"""
_MAX_ROWS = 100_000
_MAX_EVIDENCE = 4096


def _wire(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(_wire(value).encode("ascii")).hexdigest()


def _scope(scope):
    if type(scope) is not tuple or len(scope) != 3:
        raise ValueError(_ERROR)
    scope = tuple(map(_identity, scope))
    if scope[0] == scope[1]:
        raise ValueError(_ERROR)
    return scope


def _validate_intent(intent, scope, revision, prior, trusted_loss):
    # (portfolio, authority, epoch, predecessor revision, predecessor digest,
    # operation, classification, request digest, LOSS, source digest,
    # capacity digest, posted prefix digest, start, end)
    if type(intent) is not tuple or len(intent) != 14:
        raise ValueError(_ERROR)
    if (intent[:3] != scope or _advanceable_revision(intent[3]) != revision
            or _digest(intent[4]) != prior):
        raise ValueError(_ERROR)
    _identity(intent[5])
    _digest(intent[7])
    if intent[6] == "ADMISSION":
        if intent[8:] != (None,) * 6:
            raise ValueError(_ERROR)
    elif intent[6] == "ACCOUNTING_SETTLEMENT":
        if trusted_loss is None or _identity(intent[8]) != trusted_loss:
            raise ValueError(_ERROR)
        for pin in intent[9:12]:
            _digest(pin)
        start, end = intent[12:]
        if (type(start) is not int or type(end) is not int
                or not 0 <= start < end < 2**63):
            raise ValueError(_ERROR)
    else:
        # Other operation classes require an explicit reviewed wire contract.
        raise ValueError(_ERROR)


def _genesis_checkpoint(scope, genesis):
    return (0, _hash(("authority-finalized-intents-v1", _scope(scope),
                     _digest(genesis))))


def _next_checkpoint(checkpoint, intent, successor):
    return (checkpoint[0] + 1, _hash((checkpoint[1], intent, successor)))


def _read_finalized_intents_locked(db, *, scope, genesis, trusted_loss,
                                   trusted_checkpoint):
    """Return independently pinned classifications, never infer from receipts.

    A valid older prefix must fail against the separately trusted current
    checkpoint. A paired rollback of that external checkpoint is outside
    this component's protection. No default or candidate-derived pin.
    """
    scope = _scope(scope)
    prior = _digest(genesis)
    if trusted_loss is not None:
        _identity(trusted_loss)
    if (type(trusted_checkpoint) is not tuple or len(trusted_checkpoint) != 2
            or type(trusted_checkpoint[0]) is not int
            or not 0 <= trusted_checkpoint[0] <= _MAX_ROWS):
        raise ValueError(_ERROR)
    _digest(trusted_checkpoint[1])
    if (not db.in_transaction or db.row_factory is not None
            or db.text_factory is not str
            or [r[1] for r in db.execute("PRAGMA database_list")] != ["main"]):
        raise ValueError(_ERROR)
    if db.execute("SELECT sql FROM main.sqlite_master WHERE type='table' "
                  "AND name=?", (_TABLE,)).fetchall() != [(_DDL,)]:
        raise ValueError(_ERROR)
    if db.execute("SELECT name FROM main.sqlite_master WHERE type='trigger' "
                  "AND tbl_name=?", (_TABLE,)).fetchone() is not None:
        raise ValueError(_ERROR)
    checkpoint = _genesis_checkpoint(scope, genesis)
    history = []
    seen = set()
    settled = False
    effect_end = 0
    rows = db.execute("SELECT successor,operation,length(evidence) "
                      "FROM main.authority_finalized_intents_v1 "
                      "ORDER BY successor LIMIT ?", (_MAX_ROWS + 1,))
    for revision, (number, operation, length) in enumerate(rows):
        if (revision >= _MAX_ROWS or number != revision + 1
                or operation in seen or type(length) is not int
                or not 0 < length <= _MAX_EVIDENCE):
            raise ValueError(_ERROR)
        raw, = db.execute("SELECT evidence FROM main.authority_finalized_intents_v1 "
                          "WHERE successor=?", (number,)).fetchone()
        if type(raw) is not str or not raw.isascii() or len(raw) > _MAX_EVIDENCE:
            raise ValueError(_ERROR)
        value = json.loads(raw)
        if type(value) is not list or len(value) != 2 or type(value[0]) is not list:
            raise ValueError(_ERROR)
        intent, successor = tuple(value[0]), value[1]
        _validate_intent(intent, scope, revision, prior, trusted_loss)
        if intent[5] != operation or _wire((intent, successor)) != raw:
            raise ValueError(_ERROR)
        _digest(successor)
        if successor == prior or (settled and intent[6] == "ADMISSION"):
            raise ValueError(_ERROR)
        if intent[6] == "ACCOUNTING_SETTLEMENT":
            if intent[12] != effect_end:
                raise ValueError(_ERROR)
            effect_end = intent[13]
            settled = True
        checkpoint = _next_checkpoint(checkpoint, intent, successor)
        history.append((intent, successor))
        seen.add(operation)
        prior = successor
    if checkpoint != trusted_checkpoint:
        raise ValueError(_ERROR)
    return tuple(history)


def _append_finalized_intent_locked(db, *, scope, genesis, trusted_loss,
                                    trusted_checkpoint, trusted_pending_intent,
                                    trusted_successor):
    """Append inside the owner's existing authority transaction.

    The owner must independently verify exact committed financial state and
    consumed pending intent first. No caller may commit just this append and
    omit the authority pointer transition. On any exception roll back the
    entire authority transaction; never release an uncertain attempt.
    """
    history = _read_finalized_intents_locked(
        db, scope=scope, genesis=genesis, trusted_loss=trusted_loss,
        trusted_checkpoint=trusted_checkpoint)
    if len(history) >= _MAX_ROWS:
        raise ValueError(_ERROR)
    prior = history[-1][1] if history else genesis
    intent = trusted_pending_intent
    _validate_intent(intent, _scope(scope), len(history), prior, trusted_loss)
    if (any(item[0][5] == intent[5] for item in history)
            or (trusted_loss is not None and intent[6] == "ADMISSION")
            or _digest(trusted_successor) == prior):
        raise ValueError(_ERROR)
    next_pin = _next_checkpoint(trusted_checkpoint, intent, trusted_successor)
    before = db.total_changes
    cursor = db.execute("INSERT INTO main.authority_finalized_intents_v1 "
                        "(successor,operation,evidence) VALUES (?,?,?)",
                        (next_pin[0], intent[5], _wire((intent, trusted_successor))))
    if (cursor.rowcount != 1 or db.total_changes - before != 1
            or _read_finalized_intents_locked(
                db, scope=scope, genesis=genesis, trusted_loss=trusted_loss,
                trusted_checkpoint=next_pin) != history + ((intent, trusted_successor),)):
        raise ValueError(_ERROR)
    return next_pin
