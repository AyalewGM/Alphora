"""Comparison-only tests; synthetic digests are not settlement or trust proof."""
from dataclasses import replace
import unittest

from alphora.session_combined_checkpoint import (
    CheckpointComponent, CombinedCheckpointIdentity, combined_checkpoint_digest,
)


class CombinedCheckpointContractTests(unittest.TestCase):
    def setUp(self):
        self.identity = CombinedCheckpointIdentity(
            "a"*64, "b"*64, 1, "c"*64, "d"*64)
        self.parts = {
            domain: CheckpointComponent(domain, self.identity, value*64)
            for domain, value in (("provider", "e"), ("equity", "f"), ("oms", "1"))
        }

    def digest(self, identity=None, **changes):
        return combined_checkpoint_digest(
            expected_identity=self.identity if identity is None else identity,
            **dict(self.parts, **changes))

    def test_every_domain_is_mandatory_and_changes_digest(self):
        initial = self.digest()
        self.assertEqual(initial, self.digest())
        for name, part in self.parts.items():
            with self.subTest(domain=name):
                self.assertNotEqual(initial, self.digest(
                    **{name: replace(part, digest="2"*64)}))
                with self.assertRaisesRegex(ValueError, "COMPONENT"):
                    self.digest(**{name: None})
        with self.assertRaises(TypeError):
            combined_checkpoint_digest(expected_identity=self.identity,
                                       provider=self.parts["provider"],
                                       equity=self.parts["equity"])

    def test_domain_substitution_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "DOMAIN"):
            self.digest(oms=self.parts["equity"])
        with self.assertRaisesRegex(ValueError, "DOMAIN"):
            self.digest(provider=replace(self.parts["provider"], domain="oms"))

    def test_foreign_component_and_gate_replacement_are_rejected(self):
        for change in ({"authority_id": "3"*64}, {"account_digest": "3"*64},
                       {"generation": 2}, {"enrollment_digest": "3"*64},
                       {"gate_identity_digest": "3"*64}):
            foreign = replace(self.identity, **change)
            with self.subTest(change=change):
                for name, part in self.parts.items():
                    with self.assertRaisesRegex(ValueError, "IDENTITY"):
                        self.digest(**{name: replace(part, identity=foreign)})
                # A fully relabeled candidate is still rejected by retained pin.
                relabeled = {name: replace(part, identity=foreign)
                             for name, part in self.parts.items()}
                with self.assertRaisesRegex(ValueError, "IDENTITY"):
                    self.digest(**relabeled)
                self.assertNotEqual(self.digest(), self.digest(foreign, **relabeled))

    def test_malformed_identity_or_digest_fails_closed(self):
        for value in (True, 0, -1, 2**63, "1"):
            bad = replace(self.identity, generation=value)
            with self.assertRaises(ValueError):
                self.digest(bad)
            with self.assertRaises(ValueError):
                self.digest(oms=replace(self.parts["oms"], identity=bad))
        for value in ("", "A"*64, "x"*64, None, b"a"*64):
            with self.assertRaises(ValueError):
                self.digest(oms=replace(self.parts["oms"], digest=value))
