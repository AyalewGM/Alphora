"""Read-only authenticated retention floor comparison (#42).

The independent witness must retain monotonic state outside the financial
restore domain, and sign only its current durable state under a writer
fence. This module cannot establish those operational properties. It does
not authorize CAS, enrollment, recovery, BUY, or quarantine release.
"""
from secrets import token_hex

from .session_authority_contract import _canonical
from .session_checkpoint_retention_transition import RetentionEnrollment, RetentionState
from .session_combined_checkpoint import CombinedCheckpointIdentity
from .session_writer_fence import _digest


def floor_message(enrollment, challenge, floor):
    if type(enrollment) is not RetentionEnrollment or type(floor) is not RetentionState:
        raise ValueError("FLOOR_TYPE")
    if floor.enrollment.key() != enrollment.key():
        raise ValueError("FLOOR_ENROLLMENT")
    return _canonical(["alphora.authenticated-retention-floor.v1",
                       enrollment.key().hex(), _digest(challenge),
                       floor.canonical().hex()])


class AuthenticatedRetentionFloor:
    """Compare a local read against fresh evidence from a pinned witness.

    The transport and verifier are supplied by trusted configuration, not
    the local database. The caller must maintain independently enforced
    fences throughout any subsequent use. This is a point observation,
    never a reusable permission or a distributed transaction.
    """

    def __init__(self, transport, *, pinned_identity, pinned_provider,
                 pinned_retention, verify):
        if type(pinned_identity) is not CombinedCheckpointIdentity:
            raise ValueError("FLOOR_IDENTITY")
        pinned_identity.fields()
        provider = _digest(pinned_provider)
        retention = _digest(pinned_retention)
        if len({provider, retention, pinned_identity.authority_id,
                pinned_identity.gate_identity_digest}) != 4:
            raise ValueError("FLOOR_WITNESS")
        if not callable(verify):
            raise ValueError("FLOOR_VERIFIER")
        self._identity = pinned_identity
        self._provider = provider
        self._retention = retention
        self._transport = transport
        self._verify = verify

    def inspect(self, store, enrollment):
        if (type(enrollment) is not RetentionEnrollment
                or enrollment.identity != self._identity
                or enrollment.provider != self._provider
                or enrollment.retention != self._retention):
            raise ValueError("FLOOR_ENROLLMENT")
        enrollment.key()
        challenge = token_hex(32)
        floor, proof = self._transport.inspect_floor(enrollment, challenge)
        message = floor_message(enrollment, challenge, floor)
        if (type(proof) is not bytes or not 1 <= len(proof) <= 4096
                or self._verify(self._retention, message, proof) is not True):
            raise ValueError("FLOOR_UNAUTHENTICATED")
        # The reference store validates local bytes before returning the
        # canonical transcript. Missing or divergent state stays quarantined.
        if store.read(enrollment) != floor.canonical():
            raise ValueError("FLOOR_LOCAL_MISMATCH")
        return floor
