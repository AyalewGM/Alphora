"""Owner-bound, offline first-settlement recovery during durable LOSS.

Classification is read-only; only an already committed successor may be
finalized. This is not a posting or dispatch API. A trusted local owner must configure the root independently
of candidate stores and retain its pins across restart. No automatic pin
generation, caller-provided digest, reset, or trust-root rollback protection.
The fixed synthetic catalog is not an installed operational runtime.
"""
import os
from pathlib import Path
import stat
import json
from hashlib import sha256
from hmac import compare_digest

from ._enrolled_synthetic_fixture import _file_pin, _DIGEST, _SESSION, _CONFIG, _OPENING
from ._enrolled_synthetic_launcher import _owned
from ._financial_preflight import _reference_financial_catalog
from ._independent_veto_prepare import _identity
from ._pinned_local_settlement import (
    _classify_pinned_first_buy_settlement, _recover_pinned_first_buy_settlement,
)

_ERROR = "OWNER_SETTLEMENT_RECOVERY_UNVERIFIED"


def _read_owner_file(fd, name, limit):
    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(child)
        if (not stat.S_ISREG(info.st_mode) or not _owned(info)
                or info.st_nlink != 1 or not 0 < info.st_size <= limit):
            raise ValueError(_ERROR)
        with os.fdopen(os.dup(child), "rb") as stream:
            data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError(_ERROR)
        return data
    finally:
        os.close(child)


def finalize_owner_pinned_loss_successor(*, trust_root):
    """Finalize or replay the exact committed synthetic successor under LOSS.

    The owner supplies the configured root, not arbitrary request fields.
    The separately retained digest must authenticate all manifest fields,
    including the non-null LOSS token and original enrollment. The protected
    finalizer independently verifies the receipt, successor, and sticky LOSS
    under its existing locks. No financial DML or posting retry is available.
    """
    return _owner_loss_recovery(trust_root, classify=False)


def classify_owner_pinned_loss_settlement(*, trust_root):
    """Classify an interrupted synthetic settlement under the exact LOSS pin.

    QUARANTINED_PREDECESSOR is containment evidence only: without a posted
    receipt the financial store cannot corroborate the request digest. This
    report never authorizes retry, posting, finalization, or clearing LOSS.
    The same independently retained owner-root assumptions apply.
    """
    return _owner_loss_recovery(trust_root, classify=True)


def verify_owner_pinned_loss_incurred_predecessor(*, trust_root, evidence, fill):
    """Verify owner-authenticated unposted receipt and matching V2/V3 LOSS.

    Distinct manifest domain; the old status/finalization manifest can never
    authorize this check. Typed receipt/evidence must agree with the pinned
    request and current financial predecessor. No posting is enabled and
    successful return must not be reused as authority after locks release.
    """
    return _owner_loss_recovery(trust_root, classify=False,
                                incurred=(evidence, fill))


def _post_owner_pinned_loss_incurred(*, trust_root, evidence, fill):
    """Explicit owner-only synthetic first-receipt reconciliation, never dispatch.

    A separate independently pinned manifest domain is required. A failed
    or interrupted posting cannot be retried through this entry point.
    """
    return _owner_loss_recovery(trust_root, classify=False,
                                incurred=(evidence, fill), post=True)


def _owner_loss_recovery(trust_root, *, classify, incurred=None, post=False):
    try:
        root = Path(trust_root)
        if not root.is_absolute() or root.resolve(strict=True) != root:
            raise ValueError(_ERROR)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not _owned(info) or info.st_mode & 0o077:
                raise ValueError(_ERROR)
            raw = _read_owner_file(fd, "recovery.json", 8192)
            pin = _read_owner_file(fd, "recovery.sha256", 65)
            if (len(pin) != 65 or pin[-1:] != b"\n"
                    or not _DIGEST.fullmatch(pin[:-1].decode("ascii"))
                    or not compare_digest(sha256(raw).hexdigest().encode("ascii"), pin[:-1])):
                raise ValueError(_ERROR)
            doc = json.loads(raw.decode("ascii"))
            canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=True, allow_nan=False).encode("ascii")
            if (type(doc) is not dict or raw != canonical
                    or set(doc) != {"fixture", "registry", "authority", "row",
                                    "successor", "request", "loss"}
                    or doc["fixture"] != ("offline-first-settlement-loss-v1" if incurred is None
                                          else ("offline-first-incurred-loss-post-v1" if post
                                                else "offline-first-incurred-loss-v1"))):
                raise ValueError(_ERROR)
            row = doc["row"]
            if (type(row) is not list or len(row) != 14
                    or row[1:3] != ["portfolio", "authority"] or row[4] != "epoch"
                    or row[5] is not None or type(row[13]) is not int
                    or row[11:] != [None, None, 0]
                    or any(type(doc[k]) is not str or not _DIGEST.fullmatch(doc[k])
                           for k in ("successor", "request"))):
                raise ValueError(_ERROR)
            loss = _identity(doc["loss"])
            registry = _file_pin(doc["registry"])
            authority = _file_pin(doc["authority"])
            store = _file_pin(row[6:9])
            if (str(authority) != row[3]
                    or len({tuple(doc["registry"][1:]), tuple(doc["authority"][1:]),
                            tuple(row[7:9])}) != 3):
                raise ValueError(_ERROR)
            for path in (registry, authority, store):
                if root.is_relative_to(path.parent) or path.parent.is_relative_to(root):
                    raise ValueError(_ERROR)
            # Hold the owner directory descriptor through finalization.
            # The owner must keep the root and store paths stable; this does
            # not protect against a hostile OS owner replacing them.
            catalog = _reference_financial_catalog(
                session_id=_SESSION, venue_config=_CONFIG,
                checkpoint_opening_receipt=_OPENING, receipt_bearing=True,
                capacity_bearing=True)
            if incurred is not None and post:
                from ._pinned_loss_incurred import _post_loss_incurred_first_buy
                return _post_loss_incurred_first_buy(
                    registry, authority, expected_row=tuple(row),
                    expected_catalog=catalog, expected=doc["successor"],
                    trusted_request_digest=doc["request"], required_loss=loss,
                    session_id=_SESSION, venue_config=_CONFIG, opening_receipt=_OPENING,
                    evidence=incurred[0], fill=incurred[1],
                    path_pins=(tuple(doc["registry"]), tuple(doc["authority"])))
            if incurred is not None:
                from ._pinned_loss_incurred import _verify_loss_incurred_predecessor
                return _verify_loss_incurred_predecessor(
                    registry, authority, expected_row=tuple(row),
                    expected_catalog=catalog, expected=doc["successor"],
                    trusted_request_digest=doc["request"], required_loss=loss,
                    session_id=_SESSION, venue_config=_CONFIG,
                    opening_receipt=_OPENING, evidence=incurred[0], fill=incurred[1])
            operation = (_classify_pinned_first_buy_settlement if classify
                         else _recover_pinned_first_buy_settlement)
            return operation(
                registry, expected_row=tuple(row), expected_catalog=catalog,
                expected=doc["successor"], trusted_request_digest=doc["request"],
                required_loss=loss)
        finally:
            os.close(fd)
    except (OSError, UnicodeError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError(_ERROR) from exc
