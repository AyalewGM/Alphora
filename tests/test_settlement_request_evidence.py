"""Pure request-evidence tests; no owner, authentication or runtime claim."""
import unittest

from alphora._settlement_request_evidence import (
    _effect_prefix_digest, _settlement_request_digest,
    _verify_settlement_request,
)


def effect(seq, event, kind="FILL", fill="fill-1", digest="a"*64,
           order="order-1", attempt="attempt-1"):
    return (seq, event, order, attempt, kind, fill, digest)


class SettlementRequestEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.posted = (effect(1, "event-1"),)
        self.accepted = self.posted + (
            effect(2, "event-2", fill="fill-2", digest="b"*64),
            effect(3, "event-3", "CANCELLED_RELEASE", None, "c"*64),
        )
        self.args = dict(
            portfolio="portfolio", authority="authority", epoch="epoch",
            revision=7, prior="d"*64, loss="loss", operation="operation",
            session="session", policy="policy", order="order-1",
            attempt="attempt-1", posted=self.posted, accepted=self.accepted,
            trusted_prefix_digest=_effect_prefix_digest(self.posted),
        )
        self.pin = _settlement_request_digest(**self.args)

    def test_exact_request_and_release_only(self):
        self.assertIsNone(_verify_settlement_request(
            trusted_request_digest=self.pin, **self.args))
        args = dict(self.args, posted=self.accepted[:-1],
                    trusted_prefix_digest=_effect_prefix_digest(self.accepted[:-1]))
        self.assertNotEqual(_settlement_request_digest(**args), self.pin)

    def test_identity_and_payload_mutations_do_not_match_pin(self):
        for key, value in (
            ("portfolio", "other"), ("authority", "other"),
            ("epoch", "other"), ("revision", 8), ("prior", "e"*64),
            ("loss", "other"), ("operation", "other"),
            ("session", "other"), ("policy", "other"),
            ("accepted", self.accepted[:-1] + (
                effect(3, "event-3", "EXPIRED_RELEASE", None, "c"*64),)),
            ("accepted", self.accepted[:-1] + (
                effect(3, "event-3", "CANCELLED_RELEASE", None, "f"*64),)),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                _verify_settlement_request(
                    trusted_request_digest=self.pin,
                    **dict(self.args, **{key: value}))

    def test_invalid_suffix_fails_before_hash(self):
        for rows in (
            self.accepted[:-1], self.posted, self.accepted[::-1],
            self.posted + (effect(2, "event-2"), self.accepted[-1]),
            self.posted + (effect(2, "event-1", fill="fill-2"),
                           self.accepted[-1]),
            self.posted + (effect(2, "event-2", fill="fill-2", order="other"),
                           self.accepted[-1]),
            self.posted + (effect(2, "event-2", fill="fill-2", attempt="other"),
                           self.accepted[-1]),
            self.accepted + (effect(4, "event-4", fill="fill-3"),),
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                _settlement_request_digest(**dict(self.args, accepted=rows))

    def test_prefix_substitution_and_untrusted_pin_fail(self):
        changed = (effect(1, "event-1", digest="f"*64),)
        with self.assertRaises(ValueError):
            _settlement_request_digest(**dict(
                self.args, posted=changed, accepted=changed + self.accepted[1:]))
        with self.assertRaises(ValueError):
            _verify_settlement_request(trusted_request_digest="0"*64, **self.args)

    def test_effect_prefix_rejects_cross_order_attempt_alias(self):
        for first in (
                effect(1, "event-1"),
                effect(1, "event-1", "CANCELLED_RELEASE", None)):
            aliased = effect(2, "event-2", fill="fill-2", order="order-2")
            with self.subTest(first=first), self.assertRaises(ValueError):
                _effect_prefix_digest((first, aliased))
        distinct = effect(2, "event-2", fill="fill-2", order="order-2",
                          attempt="attempt-2")
        self.assertEqual(len(_effect_prefix_digest((self.posted[0], distinct))), 64)

    def test_invalid_revision_loss_and_shape(self):
        for key, value in (("revision", True), ("revision", 2**63-1),
                           ("loss", None), ("accepted", list(self.accepted)),
                           ("accepted", (effect(True, "event-1"),)
                            + self.accepted[1:])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                _settlement_request_digest(**dict(self.args, **{key: value}))


if __name__ == "__main__":
    unittest.main()
