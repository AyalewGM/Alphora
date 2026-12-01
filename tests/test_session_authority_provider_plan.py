"""Inert provider CAS planner tests, not authenticated service execution."""
from dataclasses import replace
import hashlib
import unittest

from alphora.session_authority_contract import (
    AuthorityCASProposal, AuthorityStateCandidate, _canonical,
)
from alphora.session_authority_exchange import AuthorityExchangeRequest
from alphora.session_authority_provider_plan import (
    HistoricalOnly, NewTransitionPlan, ProviderChallenge, ProviderEnrollment,
    plan_cas,
)
from alphora.session_writer_fence import JournalAnchor


class ProviderPlanTest(unittest.TestCase):
    def setUp(self):
        session = "2026-11-30"
        genesis_receipt = "a" * 64
        history = hashlib.sha256(_canonical([
            "alphora.session-writer-events.v1",
            [[1, session, "GENESIS", None, genesis_receipt]],
        ])).hexdigest()
        genesis = JournalAnchor(session, genesis_receipt, 1, history)
        self.initial = AuthorityStateCandidate("b" * 64, 7, 1, genesis)
        self.drained = replace(self.initial, sequence=2, draining=True)
        self.request = AuthorityExchangeRequest(
            "c" * 64, "d" * 64, "e" * 64, "f" * 64,
            AuthorityCASProposal(self.initial, self.drained, "1" * 64, "DRAIN"),
        )
        self.enrollment = ProviderEnrollment(
            "c" * 64, "d" * 64, "e" * 64, "b" * 64, 7, self.initial, False)
        self.challenge = ProviderChallenge(
            "f" * 64, "d" * 64, "e" * 64, 7,
            self.request.proposal.comparison_digest(), 100, False)

    def plan(self, **changes):
        kwargs = dict(request=self.request, enrollment=self.enrollment,
                      authenticated_principal_digest="e" * 64,
                      challenge=self.challenge, prior_operation=None,
                      provider_now=99)
        kwargs.update(changes)
        return plan_cas(**kwargs)

    def test_new_transition_and_exact_historical_retry(self):
        plan = self.plan()
        self.assertIs(type(plan), NewTransitionPlan)
        self.assertEqual(plan.successor, self.drained)
        self.assertEqual(plan.consume_challenge, self.challenge.challenge)
        self.assertEqual(plan.operation_id, self.request.proposal.operation_id)
        self.assertEqual(self.enrollment.current, self.initial)
        retained = replace(self.enrollment, current=self.drained)
        used = replace(self.challenge, consumed=True)
        retry = self.plan(enrollment=retained, challenge=used,
                          prior_operation=plan.record, provider_now=200)
        self.assertEqual(retry, HistoricalOnly(plan.record))
        for changes in (
            dict(enrollment=self.enrollment, challenge=used,
                 prior_operation=plan.record),  # restored predecessor
            dict(enrollment=retained, challenge=used),
            dict(enrollment=retained, prior_operation=plan.record),
            dict(enrollment=replace(retained, restore_quarantined=True),
                 challenge=used, prior_operation=plan.record),
            dict(enrollment=retained, challenge=used,
                 prior_operation=replace(plan.record, receipt_bytes=b"bad")),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.plan(**changes)

    def test_provider_scope_and_expiry_fail_closed(self):
        for changes in (
            dict(authenticated_principal_digest="0" * 64),
            dict(enrollment=None),
            dict(enrollment=replace(self.enrollment, generation=2**63)),
            dict(enrollment=replace(self.enrollment, restore_quarantined=True)),
            dict(enrollment=replace(self.enrollment, current=self.drained)),
            dict(challenge=None),
            dict(challenge=replace(self.challenge, proposal_digest="0" * 64)),
            dict(challenge=replace(self.challenge, principal_digest="0" * 64)),
            dict(challenge=replace(self.challenge, generation=True)),
            dict(challenge=replace(self.challenge, consumed=True)),
            dict(challenge=replace(self.challenge, expires_at=True)),
            dict(provider_now=100), dict(provider_now=True),
            dict(request=replace(self.request, challenge="0" * 64)),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.plan(**changes)
