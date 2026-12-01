"""Pinned detached fixture recovery; never an operational checkpoint authority.

A caller must retain the expected digest independently of the replay database.
The digest is not a signature, a trusted freshness proof, or authorization.
No checkpoint deserialization, journal rollover, or runtime wiring.
"""
from hashlib import sha256
from hmac import compare_digest
import re

from .bounded_local_replay import BoundedLocalReplay, _encode, _ident
from .replay_state_witness import replay_state_witness

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _read_checkpoint(store, segment_id):
    if type(store) is not BoundedLocalReplay:
        raise ValueError("INVALID_CHECKPOINT_STORE")
    segment_id = _ident(segment_id)
    # Read the validated chain and exact venue state under the same transaction.
    # The chain anchor commits to every ordered command, operation ID and receipt.
    with store._transaction() as db:
        venue, count, anchor = store._rebuild(db)
        payload = _encode([
            "alphora-detached-fixture-checkpoint-v1",
            store._enrollment, segment_id, count, anchor,
            replay_state_witness(venue),
        ])
        return venue, sha256(payload.encode("ascii")).hexdigest()


def capture_fixture_checkpoint(store, *, segment_id):
    """Return a digest to pin out of band for this exact bounded replay prefix.

    The segment label is a caller-supplied namespace, not a persisted segment.
    Capturing a digest from untrusted state does not make that state trustworthy.
    """
    _, digest = _read_checkpoint(store, segment_id)
    return digest


def restore_fixture_checkpoint(store, *, segment_id, expected_digest):
    """Rebuild from the retained journal and require an independently pinned digest.

    Return only a detached simulator, never a durable settlement receipt.
    Do not accept a newer, older, differently enrolled or differently labeled
    prefix. This reference restores by full replay, not compacted state.
    """
    if (type(expected_digest) is not str
            or not _DIGEST.fullmatch(expected_digest)):
        raise ValueError("INVALID_CHECKPOINT_DIGEST")
    venue, actual = _read_checkpoint(store, segment_id)
    if not compare_digest(actual, expected_digest):
        raise ValueError("CHECKPOINT_MISMATCH")
    return venue
