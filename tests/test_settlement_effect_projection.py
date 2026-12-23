"""Pure source projection contract; no runtime or authentication claim."""
import unittest

from alphora._settlement_effect_projection import (
    _contiguous_recovery_digest, _project_source, _verify_contiguous_recovery,
    _verify_effect_projection, _quantity_capacity_evidence,
    _verify_quantity_capacity,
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

    def test_attempt_cannot_be_reassigned_even_after_terminal_event(self):
        first = row(1, "ACCEPTED")
        terminal = row(2, "FILLED", fill="fill-1")
        for source in (
                (first, row(2, "ACCEPTED", "order-2", "attempt-1")),
                (first, terminal, row(3, "ACCEPTED", "order-2", "attempt-1"))):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.project(source)
        self.assertEqual(len(self.project((
            first, terminal, row(3, "ACCEPTED", "order-2", "attempt-2"),
            row(4, "FILLED", "order-2", "attempt-2", "fill-2")))[1]), 2)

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


class ContiguousRecoveryTests(unittest.TestCase):
    scope = SettlementEffectProjectionTests.scope

    def setUp(self):
        self.source = (
            row(1, "ACCEPTED"),
            row(2, "ACCEPTED", "order-2", "attempt-2"),
            row(3, "PARTIAL_FILL", fill="fill-a"),
            row(4, "PARTIAL_FILL", "order-2", "attempt-2", "fill-b"),
            row(5, "CANCELLED_RELEASE"),
            row(6, "EXPIRED_RELEASE", "order-2", "attempt-2"),
            row(7, "ACCEPTED", "order-3", "attempt-3"),
        )
        pin, self.effects = _project_source(scope=self.scope, source=self.source)
        self.args = dict(scope=self.scope, revision=1, prior="d"*64,
                         loss="loss", operation="op", source=self.source,
                         trusted_source_digest=pin, posted=(),
                         trusted_prefix_digest=_effect_prefix_digest(()), end=4)
        self.pin = _contiguous_recovery_digest(**self.args)

    def test_interleaved_orders_and_every_nonempty_prefix(self):
        self.assertIsNone(_verify_contiguous_recovery(
            trusted_request_digest=self.pin, **self.args))
        self.assertEqual([e[2] for e in self.effects],
                         ["order-1", "order-2", "order-1", "order-2"])
        pins = set()
        for end in range(1, len(self.effects)+1):
            args = dict(self.args, end=end)
            digest = _contiguous_recovery_digest(**args)
            self.assertIsNone(_verify_contiguous_recovery(
                trusted_request_digest=digest, **args))
            pins.add(digest)
        self.assertEqual(len(pins), 4)

    def test_continue_at_exact_posted_prefix_including_release(self):
        for start in (1, 2, 3):
            posted = self.effects[:start]
            args = dict(self.args, posted=posted, revision=2,
                        operation="next", prior="e"*64,
                        trusted_prefix_digest=_effect_prefix_digest(posted))
            pin = _contiguous_recovery_digest(**args)
            self.assertNotEqual(pin, self.pin)
            self.assertIsNone(_verify_contiguous_recovery(
                trusted_request_digest=pin, **args))
            with self.assertRaises(ValueError):
                _verify_contiguous_recovery(trusted_request_digest=self.pin,
                                            **args)

    def test_complete_source_pin_binds_nonfinancial_tail(self):
        shortened = self.source[:-1]
        other_pin, other_effects = _project_source(
            scope=self.scope, source=shortened)
        self.assertEqual(other_effects, self.effects)
        with self.assertRaises(ValueError):
            _contiguous_recovery_digest(**dict(self.args, source=shortened))
        with self.assertRaises(ValueError):
            _verify_contiguous_recovery(
                trusted_request_digest=self.pin,
                **dict(self.args, source=shortened,
                       trusted_source_digest=other_pin))

    def test_reject_skip_reorder_stale_prefix_and_empty_interval(self):
        for posted in (self.effects[1:2], self.effects[:2][::-1],
                       (self.effects[0][:-1]+("f"*64,),)):
            with self.subTest(posted=posted), self.assertRaises(ValueError):
                _contiguous_recovery_digest(**dict(self.args, posted=posted))
        for end in (False, 0, -1, 5, 1.0):
            with self.subTest(end=end), self.assertRaises(ValueError):
                _contiguous_recovery_digest(**dict(self.args, end=end))
        posted = self.effects[:1]
        for args in (dict(self.args, posted=posted),
                     dict(self.args, posted=posted, end=1,
                          trusted_prefix_digest=_effect_prefix_digest(posted))):
            with self.assertRaises(ValueError):
                _contiguous_recovery_digest(**args)

    def test_scope_revision_loss_and_endpoint_are_bound(self):
        for key, value in (("revision", 2), ("prior", "e"*64),
                           ("loss", "other"), ("operation", "other"),
                           ("end", 2)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                _verify_contiguous_recovery(trusted_request_digest=self.pin,
                    **dict(self.args, **{key: value}))
        scope = self.scope[:-1]+("other-policy",)
        pin, _ = _project_source(scope=scope, source=self.source)
        with self.assertRaises(ValueError):
            _verify_contiguous_recovery(
                trusted_request_digest=self.pin,
                **dict(self.args, scope=scope, trusted_source_digest=pin))
        for revision in (True, 2**63-1):
            with self.assertRaises(ValueError):
                _contiguous_recovery_digest(**dict(self.args, revision=revision))

    def test_rebased_source_cannot_continue_original_posted_prefix(self):
        # A future ownership transition must preserve the original effect
        # lineage. Rehashing the same source in a new scope changes the
        # projected effect digest, even with unchanged event/fill IDs.
        posted = self.effects[:1]
        for index in (1, 2, 3, 4):
            scope = self.scope[:index] + ("new-scope-token",) + self.scope[index+1:]
            pin, effects = _project_source(scope=scope, source=self.source)
            with self.subTest(scope_index=index):
                self.assertEqual(effects[0][:-1], posted[0][:-1])
                self.assertNotEqual(effects[0][-1], posted[0][-1])
                args = dict(self.args, scope=scope, trusted_source_digest=pin,
                            operation="new-operation", revision=2,
                            posted=posted, end=2,
                            trusted_prefix_digest=_effect_prefix_digest(posted))
                with self.assertRaises(ValueError):
                    _contiguous_recovery_digest(**args)
                # A locally reconstructed prefix is not the old trusted
                # prefix either; new source pins cannot replace that pin.
                with self.assertRaises(ValueError):
                    _contiguous_recovery_digest(
                        **dict(args, posted=effects[:1]))

    def test_full_fill_does_not_require_fabricated_release(self):
        source = (row(1, "ACCEPTED"), row(2, "FILLED", fill="full"))
        pin, effects = _project_source(scope=self.scope, source=source)
        self.assertEqual(len(effects), 1)
        args = dict(self.args, source=source, trusted_source_digest=pin, end=1)
        digest = _contiguous_recovery_digest(**args)
        self.assertIsNone(_verify_contiguous_recovery(
            trusted_request_digest=digest, **args))


class QuantityCapacityTests(unittest.TestCase):
    scope = SettlementEffectProjectionTests.scope

    def evidence(self, source, quantities, prospective=()):
        pin, _ = _project_source(scope=self.scope, source=source)
        return dict(scope=self.scope, revision=2, prior="d"*64,
                    source=source, trusted_source_digest=pin,
                    quantities=quantities, prospective=prospective)

    def test_remaining_shares_bound_interleaved_and_prospective(self):
        args = self.evidence((
            row(1, "ACCEPTED"), row(2, "ACCEPTED", "order-2", "attempt-2"),
            row(3, "PARTIAL_FILL", fill="f1"),
            row(4, "EXPIRED_RELEASE", "order-2", "attempt-2"),
        ), (10, 5, 4, 5), (("order-3", "attempt-3", 3),))
        pin, envelope = _quantity_capacity_evidence(**args)
        self.assertEqual(envelope, (10, 9))
        self.assertEqual(_verify_quantity_capacity(
            trusted_capacity_digest=pin, **args), envelope)
        # A cancellation is not assumed until source evidence includes it.
        source = args["source"] + (row(5, "CANCELLED_RELEASE"),)
        settled = self.evidence(source, (10, 5, 4, 5, 6),
                                args["prospective"])
        self.assertEqual(_quantity_capacity_evidence(**settled)[1], (4, 3))
        for key, value in (("revision", 3), ("prior", "e"*64),
                           ("quantities", (11, 5, 4, 5)),
                           ("prospective", (("order-3", "attempt-3", 2),))):
            with self.subTest(key=key), self.assertRaises(ValueError):
                _verify_quantity_capacity(trusted_capacity_digest=pin,
                                          **dict(args, **{key: value}))

    def test_quantity_lifecycle_and_malformed_prospective_fail_closed(self):
        a = row(1, "ACCEPTED")
        for kind, n in (("PARTIAL_FILL", 3), ("PARTIAL_FILL", 4),
                        ("FILLED", 2), ("CANCELLED_RELEASE", 2),
                        ("EXPIRED_RELEASE", 4)):
            fill = "f" if kind in ("PARTIAL_FILL", "FILLED") else None
            args = self.evidence((a, row(2, kind, fill=fill)), (3, n))
            with self.subTest(kind=kind, n=n), self.assertRaises(ValueError):
                _quantity_capacity_evidence(**args)
        for qty in (True, 0, -1, 1.0, 10**9+1):
            with self.subTest(qty=qty), self.assertRaises(ValueError):
                _quantity_capacity_evidence(**self.evidence((a,), (qty,)))
        for proposed in ((("order-1", "other", 1),),
                         (("z", "a", 1), ("a", "b", 1)),
                         (("z", "a", 1), ("z", "b", 1)),
                         (("z", "a", True),)):
            with self.subTest(proposed=proposed), self.assertRaises(ValueError):
                _quantity_capacity_evidence(**self.evidence((a,), (1,), proposed))

    def test_prospective_attempts_cannot_alias_any_other_obligation(self):
        first = row(1, "ACCEPTED")
        done = (first, row(2, "FILLED", fill="fill-1"))
        for source, quantities, prospective in (
                ((first,), (1,), (("order-2", "attempt-1", 1),)),
                (done, (1, 1), (("order-2", "attempt-1", 1),)),
                ((), (), (("order-2", "attempt-2", 1),
                          ("order-3", "attempt-2", 1)))):
            with self.subTest(source=source, prospective=prospective):
                with self.assertRaises(ValueError):
                    _quantity_capacity_evidence(
                        **self.evidence(source, quantities, prospective))
        self.assertEqual(_quantity_capacity_evidence(**self.evidence(
            done, (1, 1), (("order-2", "attempt-2", 1),)))[1], (2, 1))

    def test_exact_effect_and_source_limits_include_existing_history(self):
        args = self.evidence((row(1, "ACCEPTED"),), (_MAX_EFFECTS,))
        self.assertEqual(_quantity_capacity_evidence(**args)[1],
                         (_MAX_EFFECTS, _MAX_EFFECTS))
        with self.assertRaisesRegex(ValueError, "RECOVERY_CAPACITY_EXCEEDED"):
            _quantity_capacity_evidence(**dict(args, quantities=(_MAX_EFFECTS+1,)))
        # Every unit filled individually remains representable, but no
        # prospective obligation can fit once the effect history is full.
        source = tuple(r for i in range(_MAX_EFFECTS) for r in (
            row(2*i+1, "ACCEPTED", f"o{i}", f"a{i}"),
            row(2*i+2, "FILLED", f"o{i}", f"a{i}", f"f{i}")))
        done = self.evidence(source, (1,) * len(source))
        self.assertEqual(_quantity_capacity_evidence(**done)[1], (0, 0))
        with self.assertRaisesRegex(ValueError, "RECOVERY_CAPACITY_EXCEEDED"):
            _quantity_capacity_evidence(**dict(
                done, prospective=(("new", "attempt", 1),)))


if __name__ == "__main__":
    unittest.main()
