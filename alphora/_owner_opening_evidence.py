"""Owner-pinned V3 opening evidence inspection, never rollover authority.

A cooperating OS service owner provisions a private fixed directory outside
all candidate-store backups with opening.json and independently retained
opening.sha256. Pins must be obtained from trusted offline source records,
not regenerated from a request or restored book. This trust model excludes
hostile OS owners and coordinated rollback of the separate trust root.
No root creation, financial mutation, settlement, admission or retry.
"""
from contextlib import closing
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import stat

from ._enrolled_synthetic_fixture import _file_pin, _DIGEST
from ._owner_loss_settlement_recovery import _read_owner_file
from ._financial_connection_policy import _open_enrolled_financial_connection
from ._financial_operation_registry import (
    _read, _require_enrollment, _store, _pinned_authority_clear,
    _terminal_record, _revision, _digest, _V3_PENDING_PREFIX,
)
from ._independent_veto_prepare import _identity, _open
from ._financial_preflight import _financial_state_evidence_locked
from ._segment_receipt_persistence_v3 import _segment_history_locked
from ._receipt_transition_v2 import _ReceiptV2
from ._session_opening_valuation import (
    _inspect_opening_snapshot_locked, _bind_rollover_request,
)

_FIXED_ROOT = Path("/var/lib/alphora/opening-evidence-v1")
_ERROR = "OWNER_OPENING_EVIDENCE_UNVERIFIED"
_FIELDS = frozenset((
    "domain", "identity", "registry", "authority", "financial", "revision",
    "commitment", "catalog", "terminals", "segment_pins", "previous_session",
    "next_session", "checkpoint_revision", "calendar", "venue", "origin_history",
    "settled_policy_revision", "opening_evidence",
))


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def _sha(value):
    return sha256(_canonical(value)).hexdigest()


def _configured_root():
    uid = os.geteuid()
    for path in (*reversed(_FIXED_ROOT.parents), _FIXED_ROOT):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, uid)
                or info.st_mode & 0o022):
            raise ValueError(_ERROR)
        if path == _FIXED_ROOT and (info.st_uid != uid or info.st_mode & 0o077):
            raise ValueError(_ERROR)
    return _FIXED_ROOT


def _read_manifest(root, *, plan=False):
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError(_ERROR)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError(_ERROR)
        raw = _read_owner_file(fd, "opening.json", 8192)
        pin = _read_owner_file(fd, "opening.sha256", 65)
        if (len(pin) != 65 or pin[-1:] != b"\n"
                or not _DIGEST.fullmatch(pin[:-1].decode("ascii"))
                or not compare_digest(sha256(raw).hexdigest().encode("ascii"), pin[:-1])):
            raise ValueError(_ERROR)
        doc = json.loads(raw.decode("ascii"))
        if (type(doc) is not dict or _canonical(doc) != raw
                or set(doc) != (_FIELDS | {"successor_commitment", "rollover_request"}
                                if plan else _FIELDS)
                or doc["domain"] != ("offline-v3-rollover-plan-v1" if plan
                                     else "offline-v3-opening-evidence-v1")
                or type(doc["identity"]) is not list or len(doc["identity"]) != 3
                or type(doc["origin_history"]) is not list
                or len(doc["origin_history"]) != 2
                or type(doc["origin_history"][0]) is not int
                or not 0 <= doc["origin_history"][0] < 2**63
                or type(doc["settled_policy_revision"]) is not str
                or not 0 < len(doc["settled_policy_revision"]) <= 128
                or not doc["settled_policy_revision"].strip()):
            raise ValueError(_ERROR)
        for key in ("commitment", "catalog", "terminals", "segment_pins",
                    "calendar", "opening_evidence"):
            _digest(doc[key])
        if plan:
            _digest(doc["successor_commitment"])
            _digest(doc["rollover_request"])
            if doc["successor_commitment"] == doc["commitment"]:
                raise ValueError(_ERROR)
        _digest(doc["origin_history"][1])
        for key in ("revision", "checkpoint_revision"):
            _revision(doc[key])
            if doc[key] == 0:
                raise ValueError(_ERROR)
        identity = tuple(map(_identity, doc["identity"]))
        if identity[0] == identity[1]:
            raise ValueError(_ERROR)
        return doc
    finally:
        os.close(fd)


def inspect_owner_pinned_opening(**evidence):
    """Inspect independently pinned opening evidence on the fixed owner root.

    The caller supplies offline evidence, never a root, registry, opening
    digest or predecessor commitment. A successful return is a historical
    observation, not fresh authorization. The future rollover writer must
    reauthenticate the same evidence under its own commit fence.
    """
    if "plan" in evidence:
        raise ValueError(_ERROR)
    return _inspect_at_root(_configured_root(), plan=False, **evidence)


def inspect_owner_pinned_rollover_plan(**evidence):
    """Authenticate an exact prospective V3 transition, without executing it.

    The distinct owner manifest pins the successor and request digest; neither
    is accepted from the caller. No write, admission, retry or session rollover
    is authorized. The future writer must reverify and construct the exact
    successor under its own durable prearm/commit fence.
    """
    if "plan" in evidence:
        raise ValueError(_ERROR)
    return _inspect_at_root(_configured_root(), plan=True, **evidence)


def _inspect_at_root(root, *, plan=False, expected_catalog, segment_pins, venue_config,
                     calendar, final_mark_at, final_mark_received_at, opening_at,
                     decision_cutoff, marks, closing_marks=()):
    # Read independent pins before locking. Unlike the legacy shared writer,
    # this dedicated V3 inspection path never invokes a financial mutation.
    # Stable owner-controlled directories are assumed, as in installed LOSS.
    doc = _read_manifest(root, plan=plan)
    identity = tuple(doc["identity"])
    if (type(segment_pins) is not dict
            or not compare_digest(_sha(expected_catalog), doc["catalog"])
            or not compare_digest(_sha(segment_pins), doc["segment_pins"])):
        raise ValueError(_ERROR)
    pins = dict(segment_pins)
    if (pins.get("pinned_scope") != (*identity, doc["previous_session"])
            or pins.get("pinned_revision") != doc["revision"]
            or pins.get("origin_history_receipt") != doc["origin_history"][1]):
        raise ValueError(_ERROR)

    def paths():
        result = tuple(_file_pin(doc[k]) for k in ("registry", "authority", "financial"))
        if len({tuple(doc[k][1:]) for k in ("registry", "authority", "financial")}) != 3:
            raise ValueError(_ERROR)
        for path in result:
            if root.is_relative_to(path.parent) or path.parent.is_relative_to(root):
                raise ValueError(_ERROR)
        return result

    registry, authority, financial = paths()
    enrollment = (1, identity[0], identity[1], str(authority), identity[2],
                  str(financial), *doc["financial"][1:])
    with _open_enrolled_financial_connection(
            str(financial), device=doc["financial"][1],
            inode=doc["financial"][2]) as db:
        db.execute("BEGIN IMMEDIATE")
        with _pinned_authority_clear(registry, enrollment):
            with closing(_open(registry)) as reg:
                reg.execute("BEGIN IMMEDIATE")
                row = _read(reg, identity, require_terminal=True)
                _require_enrollment(row, enrollment)
                _store(registry, row, financial)
                if (row[5] is not None or row[11:] != (None, None, 0)
                        or row[9:11] != (doc["revision"], doc["commitment"])):
                    raise ValueError(_ERROR)
                witnesses = tuple(_terminal_record(reg, n)
                                  for n in range(1, row[9] + 1))
                if (any(not w[1].startswith(_V3_PENDING_PREFIX) for w in witnesses)
                        or any(a[3] != b[2] for a, b in zip(witnesses, witnesses[1:]))
                        or not compare_digest(_sha(witnesses), doc["terminals"])):
                    raise ValueError(_ERROR)
                history = _segment_history_locked(db, expected_catalog, pins=pins)
                # Current V3 owner accepts only observation history. Do not
                # pretend structural order/boundary receipts are settled.
                if any(type(item) is not _ReceiptV2 or item.kind != "observe-mark"
                       for item in history):
                    raise ValueError(_ERROR)
                domains = ("full", "receipt-content-v3", "receipt-economics-v3")
                before = tuple(_financial_state_evidence_locked(
                    db, expected_catalog, domain=d)[0] for d in domains)
                if before != (doc["commitment"], pins["pinned_head"],
                              pins["pinned_economic_head"]):
                    raise ValueError(_ERROR)
                changes = db.total_changes
                # Authenticate the actual V3 order/cursor projection on the
                # same enrolled connection, not just the structural history
                # and aggregate store commitment. For the current observation-
                # only owner this means zero admitted/settled orders. Do not
                # let a matching legacy ledger disguise untyped financial
                # history. The legacy snapshot check below remains mandatory.
                from .orders import OrderLedger
                from .broker._local_venue_lifecycle import _LocalVenueLifecycle
                from .reservations import OfflineReservations
                from .risk import DEFAULT_RISK_POLICY
                from ._local_settlement_cursor import (
                    _verify_settled_segment_cursor_locked,
                    _require_replay_matches_book,
                )
                if doc["origin_history"][0] != 0:
                    raise ValueError(_ERROR)
                ledger = OrderLedger.__new__(OrderLedger)
                ledger._db = db
                ledger._session = doc["previous_session"]
                _, replay = _verify_settled_segment_cursor_locked(
                    db, expected_catalog, ledger=ledger,
                    venue=_LocalVenueLifecycle(db), pins=pins,
                    settled_policy_revision=doc["settled_policy_revision"],
                    pinned_full_commitment=doc["commitment"])
                book = OfflineReservations._from_bound_connection(
                    db, session_id=doc["previous_session"],
                    policy=DEFAULT_RISK_POLICY)
                _require_replay_matches_book(replay, book._snapshot())
                if db.total_changes != changes or not db.in_transaction:
                    raise ValueError(_ERROR)
                valuation = _inspect_opening_snapshot_locked(
                    db, expected_catalog=expected_catalog,
                    previous_session=doc["previous_session"], venue_config=venue_config,
                    settled_policy_revision=doc["settled_policy_revision"],
                    predecessor_financial_receipt=doc["commitment"],
                    origin_history_pin=tuple(doc["origin_history"]),
                    next_session=doc["next_session"], calendar=calendar,
                    expected_calendar_sha256=doc["calendar"],
                    expected_venue_mic=doc["venue"], final_mark_at=final_mark_at,
                    final_mark_received_at=final_mark_received_at, opening_at=opening_at,
                    decision_cutoff=decision_cutoff, marks=marks,
                    closing_marks=closing_marks, expected_revision=doc["checkpoint_revision"],
                    expected_evidence_receipt=doc["opening_evidence"])
                result = valuation
                if plan:
                    result = _bind_rollover_request(
                        valuation, registry_identity=identity,
                        registry_revision=doc["revision"],
                        predecessor_financial_receipt=doc["commitment"],
                        successor_financial_receipt=doc["successor_commitment"],
                        origin_history_pin=tuple(doc["origin_history"]),
                        settled_policy_revision=doc["settled_policy_revision"],
                        expected_request_digest=doc["rollover_request"])
                if (db.total_changes != changes or not db.in_transaction
                        or before != tuple(_financial_state_evidence_locked(
                            db, expected_catalog, domain=d)[0] for d in domains)
                        or paths() != (registry, authority, financial)
                        or _read(reg, identity, require_terminal=True) != row
                        or _read_manifest(root, plan=plan) != doc):
                    raise ValueError(_ERROR)
                db.rollback()
                return result
