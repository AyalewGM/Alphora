"""Inert provider terminal-outcome evidence contract for #42 / #8.

An independent provider witness must retain an irreversible terminal outcome
per enrolled attempt outside the financial restore domain. In particular an
ABORTED attestation means the attempt is durably sealed against later commit,
not that a receipt is absent or that balances happen to match. The witness
must serialize terminal sealing with every financial writer. This module
does not implement that witness, provision trust, release quarantine or
authorize recovery. Observations expire when the trusted fences are released.
"""
from dataclasses import dataclass
from secrets import token_hex

from .session_authority_checkpoint_admission import CheckpointTicket
from .session_authority_contract import _canonical
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_writer_fence import _digest


@dataclass(frozen=True)
class TerminalOutcome:
    outcome: str
    final_digest: str


def terminal_outcome_bytes(identity, provider_witness, attempt, challenge,
                           claim, phase, intended_successor, outcome):
    if type(identity) is not CombinedCheckpointIdentity:
        raise ValueError("OUTCOME_IDENTITY")
    fields = identity.fields()
    witness = _digest(provider_witness)
    if witness in (identity.gate_identity_digest, identity.authority_id):
        raise ValueError("OUTCOME_WITNESS_NOT_DISTINCT")
    if type(claim) is not CheckpointTicket:
        raise ValueError("OUTCOME_CLAIM")
    claim.validate()
    if type(phase) is not str or phase not in ("BOUND", "PREPARED"):
        raise ValueError("OUTCOME_PHASE")
    if phase == "BOUND":
        if intended_successor is not None:
            raise ValueError("OUTCOME_PHASE")
    else:
        _digest(intended_successor)
    if type(outcome) is not TerminalOutcome or type(outcome.outcome) is not str:
        raise ValueError("OUTCOME_TYPE")
    final = _digest(outcome.final_digest)
    if outcome.outcome == "ABORTED":
        if final != claim.expected_digest:
            raise ValueError("OUTCOME_DIGEST")
    elif outcome.outcome == "COMMITTED":
        if phase != "PREPARED" or final != intended_successor:
            raise ValueError("OUTCOME_DIGEST")
    else:
        raise ValueError("OUTCOME_NOT_TERMINAL")
    return _canonical(["alphora.provider-terminal-outcome.v1", fields,
                       witness, _digest(attempt), _digest(challenge),
                       claim.ticket, claim.revision, claim.expected_digest,
                       phase, intended_successor, outcome.outcome, final])


class TerminalOutcomeInspector:
    """Read-only evidence under a trusted provider/authority fence.

    The transport may return only a durably retained terminal outcome for
    the exact claim, from a separately enrolled rollback-resistant witness.
    A positive ABORTED outcome in PREPARED is meaningful only if future
    commit of that attempt is impossible. Missing evidence is never abort.
    The verifier must be independently pinned; distinct identity digests
    alone do not establish administrative independence.
    """
    def __init__(self, transport, *, pinned_identity, pinned_provider_witness,
                 verify_proof):
        if type(pinned_identity) is not CombinedCheckpointIdentity:
            raise ValueError("OUTCOME_IDENTITY")
        pinned_identity.fields()
        witness = _digest(pinned_provider_witness)
        if witness in (pinned_identity.gate_identity_digest, pinned_identity.authority_id):
            raise ValueError("OUTCOME_WITNESS_NOT_DISTINCT")
        if not callable(verify_proof):
            raise ValueError("OUTCOME_VERIFIER")
        self._identity = pinned_identity
        self._witness = witness
        self._transport = transport
        self._verify = verify_proof

    def inspect(self, *, attempt, claim, phase, intended_successor,
                observed_digest):
        attempt = _digest(attempt)
        observed = _digest(observed_digest)
        # Validate retained intent before contacting the witness.
        if type(claim) is not CheckpointTicket:
            raise ValueError("OUTCOME_CLAIM")
        claim.validate()
        challenge = token_hex(32)
        terminal_outcome_bytes(
            self._identity, self._witness, attempt, challenge, claim, phase,
            intended_successor, TerminalOutcome("ABORTED", claim.expected_digest))
        outcome, proof = self._transport.inspect_terminal_outcome(
            self._identity, self._witness, attempt, challenge, claim, phase,
            intended_successor)
        message = terminal_outcome_bytes(
            self._identity, self._witness, attempt, challenge, claim, phase,
            intended_successor, outcome)
        if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
                or self._verify(self._witness, message, proof) is not True):
            raise ValueError("OUTCOME_UNAUTHENTICATED")
        if outcome.final_digest != observed:
            raise ValueError("OUTCOME_OBSERVATION_MISMATCH")
        return outcome
