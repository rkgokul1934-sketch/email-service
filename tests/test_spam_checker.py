"""Unit tests for Phase 1 Pre-Send Spam Linter & Content Guardrail Fixes."""
import unittest

from app.models.email_draft import EmailDraft
from app.services.email_sender_service import EmailSenderService
from app.services.spam_checker_service import SpamCheckerService


class TestSpamCheckerService(unittest.TestCase):
    def test_clean_personalized_email_passes_with_low_score(self):
        subject = "Quick thought on Acme's onboarding flow"
        body = (
            "Hi Sarah,\n\n"
            "I noticed Acme recently expanded into healthcare operations across three new regions.\n\n"
            "Teams scaling that fast often run into manual handoff bottlenecks. "
            "See our [case study](https://acme.gtmer.ai/cases) for how similar teams cut review time by 30%.\n\n"
            "Would a 15-minute walkthrough make sense this week?\n\n"
            "Best,\nAlex"
        )
        html = EmailSenderService._wrap_in_html(body)
        res = SpamCheckerService.analyze_email(subject, body, html_body=html, policy={})

        self.assertTrue(res["passed"])
        self.assertEqual(res["risk_level"], "low")
        self.assertLess(res["spam_score"], 30)
        self.assertEqual(res["metrics"]["link_count"], 1)
        self.assertEqual(res["blocking_reasons"], [])

    def test_spammy_subject_and_triggers_fail_threshold(self):
        subject = "RE: ACT NOW!! 100% FREE LIMITED TIME OFFER!!!"
        body = (
            "Hi there,\n\n"
            "CONGRATULATIONS WINNER! CLICK HERE for a CASH BONUS and GUARANTEED ROI! "
            "Visit https://bit.ly/3xyzabc today!!!\n\n"
            "Best,\nSales"
        )
        html = EmailSenderService._wrap_in_html(body)
        res = SpamCheckerService.analyze_email(subject, body, html_body=html, policy={})

        self.assertFalse(res["passed"])
        self.assertEqual(res["risk_level"], "high")
        self.assertGreaterEqual(res["spam_score"], 60)
        self.assertTrue(any("Spam score" in r for r in res["blocking_reasons"]))

    def test_markdown_links_counted_by_check_content_rules(self):
        """Markdown links converted to <a> tags must not bypass max_links_per_email."""
        draft = EmailDraft()
        draft.subject = "Resources for your team"
        draft.email_type = "cold_outreach"
        draft.body = (
            "Hi Jordan,\n\n"
            "Check [Demo](https://example.com/demo) and [Pricing](https://example.com/pricing).\n\n"
            "Best,\nAlex"
        )
        policy = {"content_rules": {"max_links_per_email": 1}}

        violation = EmailSenderService._check_content_rules(draft, policy)
        self.assertIsNotNone(violation)
        self.assertIn("too many links", violation)

    def test_forbidden_words_and_unsubscribe_blocking(self):
        draft = EmailDraft()
        draft.subject = "Quick intro"
        draft.email_type = "cold_outreach"
        draft.body = "Hi Sam,\n\nThis has crypto arbitrage alpha.\n\nBest,\nAlex"
        policy = {
            "content_rules": {
                "forbidden_words": ["crypto arbitrage"],
                "require_unsubscribe": True,
            }
        }
        violation = EmailSenderService._check_content_rules(draft, policy)
        self.assertIsNotNone(violation)
        self.assertIn("forbidden word", violation)


if __name__ == "__main__":
    unittest.main()
