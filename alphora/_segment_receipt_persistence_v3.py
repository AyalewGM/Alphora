"""V3 durable segment receipt storage, not authorization or activation.

A new trusted genesis may select this catalog. Legacy operational owners
must continue rejecting it. The common owner must authenticate predecessor
and successor pins, prove actual opening valuation and economic conservation,
reserve emergency capacity, and recover the terminal witness before any
runtime rollout. No migration or automatic recovery.
"""
from dataclasses import astuple
import json

from ._receipt_transition_v2 import _ReceiptV2, _MAX_HISTORY
from ._session_segment_history import _SessionBoundaryV3, _verify_segment_history

_NAME = "financial_operation_receipts_v3"
_ERROR = "V3_SEGMENT_RECEIPT_PERSISTENCE_UNVERIFIED"
_DDL = """CREATE TABLE financial_operation_receipts_v3 (
    successor INTEGER PRIMARY KEY CHECK(successor>0),
    instance TEXT NOT NULL UNIQUE,
    evidence TEXT NOT NULL
)"""
_MAX_EVIDENCE = 4096
# Both V2 and V3 instances obey the canonical ASCII identifier contract.
_MAX_INSTANCE = 128


def _require_segment_catalog(catalog):
    entries = tuple(row for row in catalog[2]
                    if any(value.lower().startswith("financial_operation_receipts_")
                           for value in row[1:3]))
    if (("table", _NAME, _NAME, _DDL) not in entries
            or len(entries) != 2
            or ("index", "sqlite_autoindex_financial_operation_receipts_v3_1",
                _NAME, None) not in entries):
        raise ValueError(_ERROR)


def _install_segment_receipts_locked(db):
    from ._financial_preflight import _catalog
    if not db.in_transaction:
        raise ValueError(_ERROR)
    db.execute(_DDL)
    _require_segment_catalog(_catalog(db))
    if db.execute("SELECT 1 FROM main.financial_operation_receipts_v3 "
                  "LIMIT 1").fetchone() is not None:
        raise ValueError(_ERROR)


def _encode(row):
    if type(row) is _SessionBoundaryV3:
        tag = "boundary-v3"
    elif type(row) is _ReceiptV2:
        tag = "observation-or-order-v2"
    else:
        raise ValueError(_ERROR)
    wire = json.dumps((tag, astuple(row)), ensure_ascii=True,
                      separators=(",", ":"), allow_nan=False)
    if len(wire) > _MAX_EVIDENCE:
        raise ValueError(_ERROR)
    return wire


def _decode(raw):
    if type(raw) is not str or not raw.isascii() or not 0 < len(raw) <= _MAX_EVIDENCE:
        raise ValueError(_ERROR)
    try:
        tag, fields = json.loads(raw)
        if type(fields) is not list:
            raise ValueError(_ERROR)
        if tag == "boundary-v3":
            row = _SessionBoundaryV3(*fields)
        elif tag == "observation-or-order-v2":
            if type(fields[0]) is not list:
                raise ValueError(_ERROR)
            row = _ReceiptV2(tuple(fields[0]), *fields[1:])
        else:
            raise ValueError(_ERROR)
        if _encode(row) != raw:
            raise ValueError(_ERROR)
        return row
    except (TypeError, ValueError, IndexError, RecursionError) as exc:
        raise ValueError(_ERROR) from exc


def _segment_history_locked(db, expected_catalog, *, pins):
    """Read a bounded durable history against independent owner pins."""
    from ._financial_preflight import _catalog
    if (not db.in_transaction or db.row_factory is not None
            or db.text_factory is not str
            or [row[1] for row in db.execute("PRAGMA database_list")] != ["main"]
            or _catalog(db) != expected_catalog):
        raise ValueError(_ERROR)
    _require_segment_catalog(expected_catalog)
    history = []
    # TEXT length stops at NUL in SQLite; never fetch either untrusted
    # string before checking its storage class and complete byte length.
    for n, itype, isize, etype, esize in db.execute(
            "SELECT successor,typeof(instance),length(CAST(instance AS BLOB)),"
            "typeof(evidence),length(CAST(evidence AS BLOB)) "
            "FROM main.financial_operation_receipts_v3 ORDER BY successor LIMIT ?",
            (_MAX_HISTORY + 1,)):
        if (len(history) >= _MAX_HISTORY or n != len(history) + 1
                or itype != "text" or etype != "text"
                or type(isize) is not int or not 0 < isize <= _MAX_INSTANCE
                or type(esize) is not int or not 0 < esize <= _MAX_EVIDENCE):
            raise ValueError(_ERROR)
        instance, raw = db.execute(
            "SELECT instance,evidence FROM main.financial_operation_receipts_v3 "
            "WHERE successor=?", (n,)).fetchone()
        row = _decode(raw)
        if row.successor != n or row.instance != instance:
            raise ValueError(_ERROR)
        history.append(row)
    result = tuple(history)
    _verify_segment_history(result, **pins)
    return result
