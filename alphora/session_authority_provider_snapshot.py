"""Canonical snapshot of the currently specified inert provider CAS ledger.

The trusted adapter must enumerate ALL enrollments, challenges and operations,
plus the singleton clock floor under the same serialized transaction lock.
This format covers only the existing CLAIM/DRAIN provider contract, not a
financial halt history, settlement, signing keys or a future provider schema.
A digest cannot authenticate completeness or independent storage. Never use
this version as an operational admission or rollover authority.
"""
import hashlib

from .session_authority_contract import _canonical, valid_authority_generation
from .session_authority_exchange import (
    decode_exchange_request, compare_committed_receipt,
)
from .session_authority_provider_plan import (
    ProviderEnrollment, ProviderChallenge, HistoricalOperation, _provider_time,
)
from .session_writer_fence import _digest


def provider_ledger_digest(*, authority_id, clock_floor, enrollments,
                           challenges, operations):
    """Deterministic, order-independent fingerprint of typed durable records.

    Operations are (scope, operation ID, challenge ID, HistoricalOperation)
    tuples. Reject duplicate identities, foreign records, missing links and
    noncanonical receipts. Inputs are provider-owned records, not wire claims.
    No automatic enrollment, repair or fallback to an empty snapshot.
    """
    _digest(authority_id)
    _provider_time(clock_floor)
    enrolled, issued, committed, used = {}, {}, {}, set()
    for e in enrollments:
        if type(e) is not ProviderEnrollment:
            raise ValueError("PROVIDER_SNAPSHOT_ENROLLMENT")
        for value in (e.authority_id, e.enrollment_digest, e.principal_digest,
                      e.account_digest):
            _digest(value)
        if (e.authority_id != authority_id
                or not valid_authority_generation(e.generation)
                or type(e.restore_quarantined) is not bool
                or e.enrollment_digest in enrolled):
            raise ValueError("PROVIDER_SNAPSHOT_ENROLLMENT")
        e.current.validate_history()
        if (e.current.account_digest != e.account_digest
                or e.current.generation != e.generation):
            raise ValueError("PROVIDER_SNAPSHOT_ENROLLMENT_SCOPE")
        enrolled[e.enrollment_digest] = e
    if not enrolled:
        raise ValueError("PROVIDER_SNAPSHOT_ENROLLMENT_REQUIRED")
    for c in challenges:
        if type(c) is not ProviderChallenge:
            raise ValueError("PROVIDER_SNAPSHOT_CHALLENGE")
        for value in (c.challenge, c.enrollment_digest, c.principal_digest,
                      c.proposal_digest):
            _digest(value)
        _provider_time(c.expires_at)
        key = (c.enrollment_digest, c.challenge)
        e = enrolled.get(c.enrollment_digest)
        if (e is None or c.principal_digest != e.principal_digest
                or not valid_authority_generation(c.generation)
                or c.generation != e.generation or type(c.consumed) is not bool
                or key in issued):
            raise ValueError("PROVIDER_SNAPSHOT_CHALLENGE_SCOPE")
        issued[key] = c
    for scope, op, challenge, record in operations:
        for value in (scope, op, challenge):
            _digest(value)
        key, link = (scope, op), (scope, challenge)
        e, c = enrolled.get(scope), issued.get(link)
        if (e is None or c is None or not c.consumed or key in committed
                or link in used or type(record) is not HistoricalOperation):
            raise ValueError("PROVIDER_SNAPSHOT_OPERATION_LINK")
        request = decode_exchange_request(record.request_bytes)
        if (request.authority_id != authority_id
                or request.enrollment_digest != scope
                or request.principal_digest != e.principal_digest
                or request.challenge != challenge
                or request.proposal.operation_id != op
                or request.proposal.expected.account_digest != e.account_digest
                or request.proposal.expected.generation != e.generation
                or request.proposal.comparison_digest() != c.proposal_digest):
            raise ValueError("PROVIDER_SNAPSHOT_OPERATION_SCOPE")
        compare_committed_receipt(request, record.receipt_bytes)
        committed[key] = (challenge, record)
        used.add(link)
    if used != {key for key, c in issued.items() if c.consumed}:
        raise ValueError("PROVIDER_SNAPSHOT_CONSUMED_HISTORY_MISSING")
    rows = [
        [e.enrollment_digest, e.principal_digest, e.account_digest, e.generation,
         e.current.canonical_bytes().hex(), e.restore_quarantined]
        for _, e in sorted(enrolled.items())
    ]
    tickets = [
        [scope, key, c.principal_digest, c.generation, c.proposal_digest,
         c.expires_at, c.consumed]
        for (scope, key), c in sorted(issued.items())
    ]
    receipts = [
        [scope, op, challenge, record.request_bytes.hex(), record.receipt_bytes.hex()]
        for (scope, op), (challenge, record) in sorted(committed.items())
    ]
    return hashlib.sha256(_canonical([
        "alphora.provider-cas-ledger-snapshot.v1", authority_id, clock_floor,
        rows, tickets, receipts,
    ])).hexdigest()
