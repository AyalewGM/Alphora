"""Inert record format for the shared authority completion contract.

This module does not read or verify settlement evidence, authenticate witnesses,
write a journal, clear pending intents, or authorize effects. A canonical digest
is a comparison value only. The Lead-owned durable receipt adapter and trusted
authority must validate the actual evidence before any completion CAS exists.
"""
from dataclasses import dataclass
import hashlib
import json

from .session_authority import OfflineIntentAuthority, PendingIntent, _anchor_list
from .session_writer_fence import JournalAnchor, _digest
from .session_authority_contract import valid_authority_generation

_DOMAIN = "alphora.session-completion-candidate.v1"
# Fixed schema: three date/hash/revision anchors, five other digests and
# two integer identities. Leave bounded headroom, not arbitrary JSON size.
MAX_COMPLETION_RECORD_BYTES = 2048
# Sequence identifies the retained PRE-completion authority state, not the
# journal revision or a CLAIM/DRAIN-only state-shape counter. The future
# COMPLETE CAS must separately reject successor overflow before any effect.
MAX_COMPLETION_AUTHORITY_SEQUENCE = (1 << 63) - 1
_MAX_COMPLETION_JOURNAL_REVISION = (1 << 63) - 1


def _valid_sequence(value):
    return type(value) is int and 1 <= value <= MAX_COMPLETION_AUTHORITY_SEQUENCE


def _record_list(value, length):
    if type(value) is not list or len(value) != length:
        raise ValueError("COMPLETION_INVALID_RECORD")
    return value


@dataclass(frozen=True)
class CompletionRecordCandidate:
    """Proposed immutable record, not proof that settlement occurred.

    Account identity is a canonical digest assigned by the future enrollment
    authority. Generation and sequence are explicit positive integers, not
    inferred from journal revisions. The prior authority witness binds the
    pending lifecycle state (including DRAINING); the completion record must
    never be used by itself to clear a halt or establish witness freshness.
    """

    account_digest: str
    generation: int
    authority_sequence: int
    previous_witness: str
    claim: PendingIntent
    completed_anchor: JournalAnchor
    settlement_evidence_digest: str

    def canonical_bytes(self):
        for value in (self.account_digest, self.previous_witness,
                      self.settlement_evidence_digest):
            _digest(value)
        if (not valid_authority_generation(self.generation)
                or not _valid_sequence(self.authority_sequence)):
            raise ValueError("COMPLETION_INVALID_IDENTITY")
        OfflineIntentAuthority._validate_claim_intent(self.claim)
        before = self.claim.predecessor
        admitted = self.claim.successor
        after = self.completed_anchor
        _anchor_list(after)
        if (any(anchor.revision > _MAX_COMPLETION_JOURNAL_REVISION
                for anchor in (before, admitted, after))
                or after.session_id != admitted.session_id
                or after.genesis_receipt != admitted.genesis_receipt
                or after.revision != admitted.revision + 1
                or len({before.history_digest, admitted.history_digest,
                        after.history_digest}) != 3):
            raise ValueError("COMPLETION_INVALID_ANCHOR_CHAIN")
        return json.dumps(
            [_DOMAIN, self.account_digest, self.generation,
             self.authority_sequence, self.previous_witness,
             [_anchor_list(before), _anchor_list(admitted), self.claim.action,
              self.claim.work_id, self.claim.receipt],
             _anchor_list(after), self.settlement_evidence_digest],
            ensure_ascii=True, separators=(",", ":"), allow_nan=False,
        ).encode("ascii")

    def comparison_digest(self):
        """Canonical comparison only; never a validated settlement receipt."""
        return hashlib.sha256(self.canonical_bytes()).hexdigest()

    @classmethod
    def from_canonical_bytes(cls, payload):
        """Parse exact versioned bytes; neither authenticate nor admit."""
        if (type(payload) is not bytes or not payload
                or len(payload) > MAX_COMPLETION_RECORD_BYTES):
            raise ValueError("COMPLETION_INVALID_RECORD")
        try:
            domain, account, generation, sequence, witness, raw, after, evidence = (
                _record_list(json.loads(payload.decode("ascii")), 8))
            before, admitted, action, work_id, command = _record_list(raw, 5)
            result = cls(
                account, generation, sequence, witness,
                PendingIntent(JournalAnchor(*_record_list(before, 4)),
                              JournalAnchor(*_record_list(admitted, 4)),
                              action, work_id, command),
                JournalAnchor(*_record_list(after, 4)), evidence)
            if domain != _DOMAIN or result.canonical_bytes() != payload:
                raise ValueError("COMPLETION_NONCANONICAL_RECORD")
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise ValueError("COMPLETION_INVALID_RECORD") from exc
        return result

def check_offline_completion_candidate(candidate, authority, journal_db, *,
                                       expected_account_digest,
                                       expected_generation,
                                       expected_authority_sequence,
                                       expected_witness):
    """Reject mismatched proposals before the future settlement integration.

    This is a read-only, single-generation test-double preflight. The expected
    identity and witness must be retained outside the local stores; the offline
    authority does not authenticate their provenance or freshness. The digest
    in the candidate remains UNVERIFIED financial evidence. Success returns
    None, not an authorization or a CAS token. Neither store is mutated and
    their locks are released before returning; a future completion CAS must
    revalidate under its own transaction and require positive settlement.
    """
    _check_context(candidate, authority, expected_account_digest,
                   expected_generation, expected_authority_sequence,
                   expected_witness)
    # Follow the existing authority-before-journal lock order. In particular,
    # never refresh expected_witness using recover_published_claim().
    with authority._locked():
        anchor, pending, _, _ = authority._read(expected_witness)
        if pending != candidate.claim or anchor != candidate.claim.predecessor:
            raise ValueError("COMPLETION_PENDING_MISMATCH")
        # Require the exact admitted CLAIM already in the journal. A missing
        # append or a journal already advanced to COMPLETE is not a preflight
        # success; interrupted completion needs a different recovery protocol.
        actual = authority._journal(journal_db, anchor).propose_anchored_append(
            pending.successor, action="COMPLETE", work_id=pending.work_id,
            receipt=candidate.settlement_evidence_digest)
        if actual != candidate.completed_anchor:
            raise ValueError("COMPLETION_SUCCESSOR_MISMATCH")


def _check_context(candidate, authority, expected_account_digest,
                   expected_generation, expected_authority_sequence,
                   expected_witness):
    if type(candidate) is not CompletionRecordCandidate:
        raise ValueError("COMPLETION_INVALID_RECORD")
    candidate.canonical_bytes()
    if (not valid_authority_generation(expected_generation)
            or not _valid_sequence(expected_authority_sequence)
            or candidate.account_digest != expected_account_digest
            or candidate.generation != expected_generation
            or candidate.authority_sequence != expected_authority_sequence
            or candidate.previous_witness != expected_witness):
        raise ValueError("COMPLETION_CONTEXT_MISMATCH")
    if type(authority) is not OfflineIntentAuthority:
        raise ValueError("COMPLETION_OFFLINE_AUTHORITY_REQUIRED")


def check_offline_completion_gap(candidate, authority, journal_db, *,
                                 expected_account_digest,
                                 expected_generation,
                                 expected_authority_sequence,
                                 expected_witness):
    """Compare an already-appended COMPLETE with a retained candidate.

    Read-only quarantine diagnostics for a journal-ahead crash. Success is
    None, not settlement proof, recovery authorization, or a fresh witness.
    Candidate and context must be independently retained, never reconstructed
    from a potentially restored store. No append, redispatch, pending-clear,
    freeze, halt change, or runtime activation is performed. A future CAS
    must repeat verification under its own locks with authenticated receipts.
    """
    _check_context(candidate, authority, expected_account_digest,
                   expected_generation, expected_authority_sequence,
                   expected_witness)
    with authority._locked():
        anchor, pending, _, _ = authority._read(expected_witness)
        if pending != candidate.claim or anchor != candidate.claim.predecessor:
            raise ValueError("COMPLETION_PENDING_MISMATCH")
        journal = authority._journal(journal_db, anchor)
        with journal._transaction():
            state, _, _ = journal._read()
            rows = journal._rows()
            event = (candidate.completed_anchor.revision,
                     pending.successor.session_id, "COMPLETE",
                     pending.work_id, candidate.settlement_evidence_digest)
            if (journal._anchor_rows(rows, state.revision)
                    != candidate.completed_anchor):
                raise ValueError("COMPLETION_GAP_ANCHOR_MISMATCH")
            if (rows[-1] != event or
                    journal._anchor_rows(rows[:-1], pending.successor.revision)
                    != pending.successor or
                    pending.work_id in state.pending):
                raise ValueError("COMPLETION_GAP_TRANSITION_MISMATCH")
