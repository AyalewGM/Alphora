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

_DOMAIN = "alphora.session-completion-candidate.v1"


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
        if (type(self.generation) is not int or self.generation < 1
                or type(self.authority_sequence) is not int
                or self.authority_sequence < 1):
            raise ValueError("COMPLETION_INVALID_IDENTITY")
        OfflineIntentAuthority._validate_claim_intent(self.claim)
        before = self.claim.predecessor
        admitted = self.claim.successor
        after = self.completed_anchor
        _anchor_list(after)
        if (after.session_id != admitted.session_id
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
        if type(payload) is not bytes:
            raise ValueError("COMPLETION_INVALID_RECORD")
        try:
            domain, account, generation, sequence, witness, raw, after, evidence = (
                json.loads(payload.decode("ascii")))
            before, admitted, action, work_id, command = raw
            result = cls(
                account, generation, sequence, witness,
                PendingIntent(JournalAnchor(*before), JournalAnchor(*admitted),
                              action, work_id, command),
                JournalAnchor(*after), evidence)
            if domain != _DOMAIN or result.canonical_bytes() != payload:
                raise ValueError("COMPLETION_NONCANONICAL_RECORD")
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise ValueError("COMPLETION_INVALID_RECORD") from exc
        return result
