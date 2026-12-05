"""Read-only, dual-witness terminal evidence for offline #42 recovery.

The provider and an independently enrolled retention authority must agree on
the exact terminal outcome. Neither may sign until its own durable conditions
are satisfied; the retention authority must never sign a pending reservation.
The caller must hold the real provider and authority fences for the entire
observation and any subsequent recovery decision. This contract provides no
storage provisioning, writer exclusion, recovery or admission authorization.
"""
from hashlib import sha256
from secrets import token_hex

from .session_authority_checkpoint_admission import CheckpointTicket
from .session_authority_contract import _canonical
from .session_checkpoint_terminal_outcome import (
    TerminalOutcome, terminal_outcome_bytes,
)
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_writer_fence import _digest


def retained_terminal_outcome_bytes(identity, provider_witness, retention_witness,
                                    attempt, challenge, claim, phase,
                                    intended_successor, outcome):
    provider_message = terminal_outcome_bytes(
        identity, provider_witness, attempt, challenge, claim, phase,
        intended_successor, outcome)
    retention = _digest(retention_witness)
    if retention in (provider_witness, identity.gate_identity_digest,
                     identity.authority_id):
        raise ValueError("RETENTION_WITNESS_NOT_DISTINCT")
    return _canonical(["alphora.retained-terminal-outcome.v1", retention,
                       sha256(provider_message).hexdigest()])


def _verified(verifier, witness, message, proof):
    return (type(proof) is bytes and 1 <= len(proof) <= 4096
            and verifier(witness, message, proof) is True)


class RetainedTerminalOutcomeInspector:
    """Require fresh matching provider AND independent retained-seal proofs.

    The transport may not substitute cached or caller-supplied retention
    evidence. Identities and verifiers must come from trusted enrollment
    outside the financial restore domain. Distinct identity strings alone
    cannot prove administrative independence. Missing, pending or ambiguous
    retention evidence is an error, never a rollback or admission grant.
    """

    def __init__(self, transport, *, pinned_identity, pinned_provider_witness,
                 pinned_retention_witness, verify_provider, verify_retention):
        if type(pinned_identity) is not CombinedCheckpointIdentity:
            raise ValueError("OUTCOME_IDENTITY")
        pinned_identity.fields()
        provider = _digest(pinned_provider_witness)
        retention = _digest(pinned_retention_witness)
        if provider in (pinned_identity.authority_id,
                        pinned_identity.gate_identity_digest):
            raise ValueError("OUTCOME_WITNESS_NOT_DISTINCT")
        if retention in (provider, pinned_identity.authority_id,
                         pinned_identity.gate_identity_digest):
            raise ValueError("RETENTION_WITNESS_NOT_DISTINCT")
        if not callable(verify_provider) or not callable(verify_retention):
            raise ValueError("RETENTION_VERIFIER")
        self._identity = pinned_identity
        self._provider = provider
        self._retention = retention
        self._transport = transport
        self._verify_provider = verify_provider
        self._verify_retention = verify_retention

    def inspect(self, *, attempt, claim, phase, intended_successor,
                observed_digest):
        attempt = _digest(attempt)
        observed = _digest(observed_digest)
        if type(claim) is not CheckpointTicket:
            raise ValueError("OUTCOME_CLAIM")
        claim.validate()
        challenge = token_hex(32)
        args = (self._identity, self._provider, self._retention, attempt,
                challenge, claim, phase, intended_successor)
        retained_terminal_outcome_bytes(
            *args, TerminalOutcome("ABORTED", claim.expected_digest))
        outcome, provider_proof, retention_proof = (
            self._transport.inspect_retained_terminal_outcome(*args))
        provider_message = terminal_outcome_bytes(
            self._identity, self._provider, attempt, challenge, claim, phase,
            intended_successor, outcome)
        retention_message = retained_terminal_outcome_bytes(*args, outcome)
        if not _verified(self._verify_provider, self._provider,
                         provider_message, provider_proof):
            raise ValueError("OUTCOME_UNAUTHENTICATED")
        if not _verified(self._verify_retention, self._retention,
                         retention_message, retention_proof):
            raise ValueError("RETENTION_UNAUTHENTICATED")
        if outcome.final_digest != observed:
            raise ValueError("OUTCOME_OBSERVATION_MISMATCH")
        return outcome
