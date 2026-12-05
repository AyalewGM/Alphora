"""Inert common comparison contract for P0 #42 and OMS #8.

A future trusted adapter must obtain every component from the same fenced,
serialized financial transaction (or a separately reviewed atomic protocol),
and pin identity from independent enrollment, not from a request or the
restorable provider database. A digest is not authentication, proof of commit,
or authorization. No gate provisioning, runtime writers or recovery here.
"""
from dataclasses import dataclass
import hashlib

from .session_authority_contract import _canonical, valid_authority_generation
from .session_writer_fence import _digest


@dataclass(frozen=True)
class CombinedCheckpointIdentity:
    authority_id: str
    account_digest: str
    generation: int
    enrollment_digest: str
    gate_identity_digest: str

    def fields(self):
        for value in (self.authority_id, self.account_digest,
                      self.enrollment_digest, self.gate_identity_digest):
            _digest(value)
        if not valid_authority_generation(self.generation):
            raise ValueError("COMBINED_CHECKPOINT_GENERATION")
        return [self.authority_id, self.account_digest, self.generation,
                self.enrollment_digest, self.gate_identity_digest]


@dataclass(frozen=True)
class CheckpointComponent:
    domain: str
    identity: CombinedCheckpointIdentity
    digest: str


def combined_checkpoint_digest(*, expected_identity, provider, equity, oms):
    """Require all three domain-specific snapshots with one pinned identity.

    Provider covers CAS authority/clock/receipts; equity covers session policy,
    marks and halt history; OMS must cover settled cash, holdings, fees,
    reservations, open orders and durable replay history. No optional component
    or fallback digest is accepted. Callers remain responsible for completeness,
    verified identity mapping, serialization, and independent retention.
    """
    if type(expected_identity) is not CombinedCheckpointIdentity:
        raise ValueError("COMBINED_CHECKPOINT_IDENTITY")
    fields = expected_identity.fields()
    components = []
    for domain, component in (("provider", provider), ("equity", equity),
                              ("oms", oms)):
        if type(component) is not CheckpointComponent:
            raise ValueError("COMBINED_CHECKPOINT_COMPONENT")
        if type(component.domain) is not str or component.domain != domain:
            raise ValueError("COMBINED_CHECKPOINT_DOMAIN")
        if (type(component.identity) is not CombinedCheckpointIdentity
                or component.identity.fields() != fields):
            raise ValueError("COMBINED_CHECKPOINT_IDENTITY")
        components.append([domain, _digest(component.digest)])
    return hashlib.sha256(_canonical([
        "alphora.combined-financial-checkpoint.v1", fields, components,
    ])).hexdigest()
