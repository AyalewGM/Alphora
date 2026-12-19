"""Inert, versioned request contract for an independently administered authority.

No service, credentials, transport, authentication, local enrollment, persistence
or runtime call sites. Canonical bytes are comparison/signing inputs, not proof.
An external authority must independently authenticate enrollment and requests,
retain full CAS records outside the local restore domain, and atomically compare
the exact current state before publication. Completion is intentionally absent.
"""
from dataclasses import dataclass, replace
import hashlib
import json

from .session_authority import (
    OfflineIntentAuthority, PendingIntent, _anchor_list, _encode, _witness,
)
from .session_writer_fence import JournalAnchor, _digest


# Shared provider storage contract: positive signed 64-bit SQL BIGINT.
# No coercion, wraparound or implicit generation reset is permitted.
MAX_AUTHORITY_GENERATION = (1 << 63) - 1


def valid_authority_generation(value):
    return type(value) is int and 1 <= value <= MAX_AUTHORITY_GENERATION


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


@dataclass(frozen=True)
class AuthorityStateCandidate:
    account_digest: str
    generation: int
    sequence: int
    genesis: JournalAnchor
    pending: PendingIntent | None = None
    draining: bool = False

    def canonical_bytes(self):
        _digest(self.account_digest)
        _anchor_list(self.genesis)
        if (not valid_authority_generation(self.generation)
                or type(self.sequence) is not int
                or type(self.draining) is not bool
                or self.genesis.revision != 1
                or self.sequence != 1 + int(self.pending is not None)
                + int(self.draining)):
            raise ValueError("AUTHORITY_CONTRACT_STATE_INVALID")
        claim = None
        if self.pending is not None:
            OfflineIntentAuthority._validate_claim_intent(self.pending)
            if self.pending.predecessor != self.genesis:
                raise ValueError("AUTHORITY_CONTRACT_PREDECESSOR")
            claim = [_anchor_list(self.pending.predecessor),
                     _anchor_list(self.pending.successor), self.pending.action,
                     self.pending.work_id, self.pending.receipt]
        return _canonical(["alphora.authority-state-candidate.v1",
                           self.account_digest, self.generation, self.sequence,
                           _anchor_list(self.genesis), claim, self.draining])

    def validate_history(self):
        """Reconstruct the only supported history (GENESIS, optional CLAIM).

        Shape-valid digests alone are not proof of the exact successor. An
        authority must reject a proposal with an invented history before CAS.
        This is a deterministic check, not authentication or freshness.
        """
        self.canonical_bytes()
        genesis_row = [1, self.genesis.session_id, "GENESIS", None,
                       self.genesis.genesis_receipt]
        rows = [genesis_row]
        def history_digest():
            return hashlib.sha256(_canonical(
                ["alphora.session-writer-events.v1", rows])).hexdigest()
        if self.genesis.history_digest != history_digest():
            raise ValueError("AUTHORITY_CONTRACT_GENESIS_HISTORY_MISMATCH")
        if self.pending is not None:
            rows.append([2, self.genesis.session_id, self.pending.action,
                         self.pending.work_id, self.pending.receipt])
            if self.pending.successor.history_digest != history_digest():
                raise ValueError("AUTHORITY_CONTRACT_CLAIM_HISTORY_MISMATCH")

    def comparison_digest(self):
        return hashlib.sha256(self.canonical_bytes()).hexdigest()

    def local_comparison_witness(self):
        """Expected local payload hash only; never an authenticated witness."""
        self.canonical_bytes()
        return _witness(_encode(self.genesis, self.pending, self.draining))


@dataclass(frozen=True)
class AuthorityCASProposal:
    expected: AuthorityStateCandidate
    successor: AuthorityStateCandidate
    operation_id: str
    action: str

    def canonical_bytes(self):
        if (type(self.expected) is not AuthorityStateCandidate
                or type(self.successor) is not AuthorityStateCandidate):
            raise ValueError("AUTHORITY_CONTRACT_STATE_INVALID")
        before = self.expected.canonical_bytes()
        after = self.successor.canonical_bytes()
        self.expected.validate_history()
        self.successor.validate_history()
        _digest(self.operation_id)
        if self.action == "CLAIM":
            claim = self.successor.pending
            if (self.expected.draining or self.expected.pending is not None
                    or claim is None or claim.work_id != self.operation_id):
                raise ValueError("AUTHORITY_CONTRACT_CLAIM_INVALID")
            exact = replace(self.expected, sequence=self.expected.sequence + 1,
                            pending=claim)
        elif self.action == "DRAIN":
            if (self.expected.draining or
                    (self.expected.pending is not None
                     and self.operation_id == self.expected.pending.work_id)):
                raise ValueError("AUTHORITY_CONTRACT_DRAIN_INVALID")
            exact = replace(self.expected, sequence=self.expected.sequence + 1,
                            draining=True)
        else:
            raise ValueError("AUTHORITY_CONTRACT_ACTION_INVALID")
        if exact != self.successor:
            raise ValueError("AUTHORITY_CONTRACT_SUCCESSOR_MISMATCH")
        return _canonical(["alphora.authority-cas-proposal.v1",
                           self.operation_id, self.action,
                           json.loads(before), json.loads(after)])

    def comparison_digest(self):
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


def current_read_challenge_bytes(expected, challenge):
    """Bind a fresh caller-generated challenge to exact independently retained state.

    The future authenticated service must sign/respond with the challenge and
    its own current state, not echo caller state. The caller must generate a
    fresh challenge for each read, authenticate the responding authority and
    enforce one-time use outside the local database restore domain.
    """
    if type(expected) is not AuthorityStateCandidate:
        raise ValueError("AUTHORITY_CONTRACT_STATE_INVALID")
    _digest(challenge)
    return _canonical(["alphora.authority-current-read.v1", challenge,
                       json.loads(expected.canonical_bytes())])


def compare_current_read(expected, challenge, response_bytes):
    """Comparison after external authentication, not authentication itself.

    Reject missing, stale, conflicting and noncanonical observations. Even a
    matching response does not grant permission: a live authority CAS must
    repeat exact-state comparison. Unknown higher sequence requires separate
    operation-history reconciliation, not replacement of retained state.
    """
    if type(expected) is not AuthorityStateCandidate:
        raise ValueError("AUTHORITY_CONTRACT_STATE_INVALID")
    expected.validate_history()
    if (type(response_bytes) is not bytes or
            response_bytes != current_read_challenge_bytes(expected, challenge)):
        raise ValueError("AUTHORITY_CONTRACT_CURRENT_READ_MISMATCH")


# The supported one-generation contract has a fixed small shape. Bound input
# before parsing untrusted wire data; no network endpoint consumes this yet.
_MAX_CAS_WIRE_BYTES = 4096


def _wire_list(value, length):
    if type(value) is not list or len(value) != length:
        raise ValueError("AUTHORITY_CONTRACT_WIRE_SHAPE")
    return value


def _wire_state(value):
    domain, account, generation, sequence, genesis, raw_claim, draining = (
        _wire_list(value, 7))
    if domain != "alphora.authority-state-candidate.v1":
        raise ValueError("AUTHORITY_CONTRACT_WIRE_DOMAIN")
    anchor = JournalAnchor(*_wire_list(genesis, 4))
    claim = None
    if raw_claim is not None:
        before, after, action, work, receipt = _wire_list(raw_claim, 5)
        claim = PendingIntent(JournalAnchor(*_wire_list(before, 4)),
                              JournalAnchor(*_wire_list(after, 4)),
                              action, work, receipt)
    state = AuthorityStateCandidate(account, generation, sequence, anchor,
                                    claim, draining)
    state.validate_history()
    return state


def decode_cas_proposal(payload):
    """Bounded canonical wire decoding, not authentication or a CAS service.

    Reconstruct typed states, recompute both histories, validate the exact
    transition and reject alternate encodings. A provider must authenticate
    the request and compare against its independently enrolled current state
    atomically; parsing never grants admission or clears obligations.
    """
    if (type(payload) is not bytes or not payload
            or len(payload) > _MAX_CAS_WIRE_BYTES):
        raise ValueError("AUTHORITY_CONTRACT_WIRE_SIZE_OR_TYPE")
    try:
        domain, operation, action, before, after = _wire_list(
            json.loads(payload.decode("ascii")), 5)
        if domain != "alphora.authority-cas-proposal.v1":
            raise ValueError("AUTHORITY_CONTRACT_WIRE_DOMAIN")
        proposal = AuthorityCASProposal(_wire_state(before), _wire_state(after),
                                        operation, action)
        if proposal.canonical_bytes() != payload:
            raise ValueError("AUTHORITY_CONTRACT_WIRE_NONCANONICAL")
        return proposal
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("AUTHORITY_CONTRACT_WIRE_INVALID") from exc
