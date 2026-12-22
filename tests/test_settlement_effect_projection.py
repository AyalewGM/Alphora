"""Pure source projection contract; no runtime or authentication claim."""
import unittest

from alphora._settlement_effect_projection import (
    _project_source, _verify_effect_projection,
)
from alphora._settlement_request_evidence import (
    _MAX_EFFECTS, _effect_prefix_digest, _settlement_request_digest,
    _verify_settlement_request,
)


def row(seq, kind, order="order-1", attempt="attempt-1", fill=None,
        payload="a"*64):
    return (seq, f"event-{seq}", order, attempt, kind, fill, payload)


class SettlementEffectProjectionTests(unittest.TestCase):
    scope = ("portfolio", "authority", "epoch", "session", "policy")

    def project(self, source):
        return _project_source(scope=self.scope, source=source)

    def verify(self, source, pin):
        return _verify_effect_projection(scope=self.scope, source=source,
                                         trusted_source_digest=pin)

    def test_interleaved_acceptances_do_not_renumber_provenance(self):
        source = (row(1, "ACCEPTED"),
                  row(2, "PARTIAL_FILL", fill="fill-1"),
                  row(3, "ACCEPTED", "order-2", "attempt-2"),
                  row(4, "CANCELLED_RELEASE"))
        pin, effects = self.project(source)
        self.assertEqual(self.verify(source, pin), effects)
        self.assertEqual([(e[0], e[1], e[4]) for e in effects],
                         [(1, "event-2", "FILL"),
                          (2, "event-4", "CANCELLED_RELEASE")])
        self.assertEqual(self.project(source[:2])[1], effects[:1])
        self.assertEqual(self.project(source[:3])[1], effects[:1])
        tail = source + (row(5, "ACCEPTED", "order-3", "attempt-3"),)
        tail_pin, tail_effects = self.project(tail)
        self.assertNotEqual(tail_pin, pin)
        self.assertEqual(tail_effects, effects)
        with self.assertRaises(ValueError):
            self.verify(tail, pin)

    def test_release_only_suffix_is_a_valid_request(self):
        for terminal in ("CANCELLED_RELEASE", "EXPIRED_RELEASE"):
            with self.subTest(terminal=terminal):
                source = (row(1, "ACCEPTED"),
                          row(2, "PARTIAL_FILL", fill="fill-1"),
                          row(3, terminal))
                pin, _ = self.project(source)
                accepted = self.verify(source, pin)
                posted = accepted[:1]
                args = dict(portfolio=self.scope[0], authority=self.scope[1],
                            epoch=self.scope[2], session=self.scope[3],
                            policy=self.scope[4], revision=1, prior="d"*64,
                            loss="loss", operation="operation", order="order-1",
                            attempt="attempt-1", posted=posted, accepted=accepted,
                            trusted_prefix_digest=_effect_prefix_digest(posted))
                request = _settlement_request_digest(**args)
                self.assertIsNone(_verify_settlement_request(
                    trusted_request_digest=request, **args))

    def test_original_acceptance_and_economic_payload_are_bound(self):
        source = (row(1, "ACCEPTED"),
                  row(2, "PARTIAL_FILL", fill="fill-1"),
                  row(3, "EXPIRED_RELEASE"))
        pin, effects = self.project(source)
        for i in range(len(source)):
            modified = source[:i] + (source[i][:-1] + ("b"*64,),) + source[i+1:]
            with self.subTest(i=i):
                other_pin, other_effects = self.project(modified)
                self.assertNotEqual(other_pin, pin)
                self.assertNotEqual(other_effects, effects)
                with self.assertRaises(ValueError):
                    self.verify(modified, pin)
        with self.assertRaises(ValueError):
            _verify_effect_projection(scope=self.scope[:-1]+("other",),
                                      source=source, trusted_source_digest=pin)

    def test_malformed_or_incomplete_lifecycle_is_rejected(self):
        a = row(1, "ACCEPTED")
        p = row(2, "PARTIAL_FILL", fill="fill-1")
        f = row(2, "FILLED", fill="fill-1")
        c = row(3, "CANCELLED_RELEASE")
        for source in ((p,), (a, c), (a, p, p), (a, f, c),
                       (a, row(2, "PARTIAL_FILL", attempt="wrong", fill="fill-1")),
                       (a, p, row(3, "PARTIAL_FILL", fill="fill-1")),
                       (a, row(2, "EXPIRED_RELEASE", fill="fill-1")),
                       (a, row(2, "ACCEPTED"))):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.project(source)

    def test_effect_capacity_boundary_and_overflow(self):
        source = (row(1, "ACCEPTED"),) + tuple(
            row(i, "PARTIAL_FILL", fill=f"fill-{i}")
            for i in range(2, _MAX_EFFECTS+1))
        terminal = row(_MAX_EFFECTS+1, "EXPIRED_RELEASE")
        pin, effects = self.project(source + (terminal,))
        self.assertEqual(len(effects), _MAX_EFFECTS)
        self.assertEqual(self.verify(source + (terminal,), pin), effects)
        overflow = source + (
            row(_MAX_EFFECTS+1, "PARTIAL_FILL", fill="last-fill"),
            row(_MAX_EFFECTS+2, "EXPIRED_RELEASE"))
        with self.assertRaises(ValueError):
            self.project(overflow)
        # A full prefix is representable, but its outstanding release is not.
        # This is a runtime integration blocker, not permission to drop it.
        self.assertEqual(len(self.project(overflow[:-1])[1]), _MAX_EFFECTS)


if __name__ == "__main__":
    unittest.main()
