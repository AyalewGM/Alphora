"""Offline signing-input contract for an independent authority CAS exchange.

Threat model / deployment gate:
- Local journal, authority database, cached observations and local backups may
  all be restored together. An independently administered provider and its
  enrollment, challenge ledger, state and receipts must survive that restore.
- Enrollment is externally authorized and pins authority identity, account,
  generation, request principal, trust root and initial state. The caller
  cannot choose or replace these values using a restored local record.
- Provider-issued unpredictable one-use challenges bind the exact request
  below. Authenticate the request and authorize the principal, then atomically
  consume the challenge, compare the exact enrolled state and commit the
  successor and immutable operation receipt. No check-then-write split.
- Identical retry after a lost response returns the original historical
  receipt, never fresh authority. Changed request under the same challenge
  or operation identity must fail closed. A fresh current-state read and CAS
  are required for further work. Missing/ambiguous outcomes quarantine work.
- Authenticate the provider response using the externally retained trust
  root, not a key or identity supplied by the response itself. Never treat
  these bytes, a matching digest, or a caller-supplied flag as authentication.
- No COMPLETE, rollover, settlement release, network, keys, service, or
  runtime authorization in this module. This is only the transcript format.
"""
from dataclasses import dataclass
import hashlib
import json

from .session_authority_contract import AuthorityCASProposal, _canonical
from .session_writer_fence import _digest


@dataclass(frozen=True)
class AuthorityExchangeRequest:
    authority_id: str
    enrollment_digest: str
    principal_digest: str
    challenge: str
    proposal: AuthorityCASProposal

    def canonical_bytes(self):
        for value in (self.authority_id, self.enrollment_digest,
                      self.principal_digest, self.challenge):
            _digest(value)
        if type(self.proposal) is not AuthorityCASProposal:
            raise ValueError("AUTHORITY_EXCHANGE_PROPOSAL_INVALID")
        return _canonical(["alphora.authority-exchange-request.v1",
                           self.authority_id, self.enrollment_digest,
                           self.principal_digest, self.challenge,
                           json.loads(self.proposal.canonical_bytes())])

    def request_digest(self):
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


def committed_receipt_bytes(request):
    """Exact historical COMMITTED receipt signing input, not current state.

    The future provider must generate this only from its atomically committed
    record. Anyone can compute these bytes; no verification or proof of commit
    is performed here. There is intentionally no denial-as-success format.
    """
    if type(request) is not AuthorityExchangeRequest:
        raise ValueError("AUTHORITY_EXCHANGE_REQUEST_INVALID")
    request_digest = request.request_digest()
    return _canonical(["alphora.authority-exchange-committed.v1",
                       request.authority_id, request.enrollment_digest,
                       request.principal_digest, request.challenge,
                       request_digest, request.proposal.operation_id,
                       json.loads(request.proposal.successor.canonical_bytes())])


def compare_committed_receipt(request, receipt):
    """Compare exact historical receipt bytes AFTER external authentication.

    This is non-authorizing even when equal. A replayed committed receipt can
    be true but obsolete. It cannot satisfy a fresh current-state read, clear
    financial obligations, or authorize admission.
    """
    if (type(receipt) is not bytes or
            receipt != committed_receipt_bytes(request)):
        raise ValueError("AUTHORITY_EXCHANGE_RECEIPT_MISMATCH")
